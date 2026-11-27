"""Tabla `urbanmove-reservations` (clave `reservation_id`, GSI `user-index`: user_id + created_at)."""

import time
from datetime import UTC, datetime
from typing import Any

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from urbanmove_common.dynamo import failed_condition_indexes, from_dynamo, is_condition_failure
from urbanmove_common.locks import UserLock

PENDING, CONFIRMED, CANCELLED, EXPIRED, CONSUMED = (
    "PENDING",
    "CONFIRMED",
    "CANCELLED",
    "EXPIRED",
    "CONSUMED",
)
ACTIVE = (PENDING, CONFIRMED)


class InvalidTransition(Exception):
    pass


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat()


class ReservationRepository:
    def __init__(self, table) -> None:
        self.table = table
        self.client = table.meta.client
        self.lock = UserLock(table, "reservation_id", self._is_active)

    def _is_active(self, reservation_id: str) -> bool | None:
        item = self.get(reservation_id)
        return None if item is None else item["status"] in ACTIVE

    def create(self, item: dict[str, Any]) -> None:
        self.table.put_item(Item=item, ConditionExpression="attribute_not_exists(reservation_id)")

    def get(self, reservation_id: str) -> dict[str, Any] | None:
        item = self.table.get_item(Key={"reservation_id": reservation_id}, ConsistentRead=True)
        return from_dynamo(item["Item"]) if "Item" in item else None

    def list_by_user(self, user_id: str, status: str | None = None) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {
            "IndexName": "user-index",
            "KeyConditionExpression": Key("user_id").eq(user_id),
            "ScanIndexForward": False,
        }
        items = from_dynamo(self.table.query(**kwargs).get("Items", []))
        return [i for i in items if status is None or i["status"] == status]

    def confirm(self, reservation_id: str, ttl_seconds: int) -> dict[str, Any]:
        now = time.time()
        try:
            result = self.table.update_item(
                Key={"reservation_id": reservation_id},
                UpdateExpression=(
                    "SET #s = :confirmed, confirmed_at = :now_iso, updated_at = :now_iso, "
                    "expires_at = :exp_iso, expires_at_epoch = :exp"
                ),
                ConditionExpression="#s = :pending AND expires_at_epoch > :now",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":confirmed": CONFIRMED,
                    ":pending": PENDING,
                    ":now": int(now),
                    ":now_iso": iso(now),
                    ":exp": int(now + ttl_seconds),
                    ":exp_iso": iso(now + ttl_seconds),
                },
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if is_condition_failure(exc):
                raise InvalidTransition(reservation_id) from exc
            raise
        return from_dynamo(result["Attributes"])

    def finish(
        self,
        reservation: dict[str, Any],
        to_status: str,
        from_statuses: tuple[str, ...],
        *,
        only_if_expired: bool = False,
    ) -> None:
        """Pasa a un estado terminal y libera el bloqueo del usuario en una sola transacción."""
        now = time.time()
        condition = "#s IN (" + ", ".join(f":f{i}" for i in range(len(from_statuses))) + ")"
        values: dict[str, Any] = {f":f{i}": s for i, s in enumerate(from_statuses)}
        values.update({":to": to_status, ":now_iso": iso(now)})
        if only_if_expired:
            condition += " AND expires_at_epoch <= :now"
            values[":now"] = int(now)
        try:
            self.client.transact_write_items(
                TransactItems=[
                    {
                        "Update": {
                            "TableName": self.table.name,
                            "Key": {"reservation_id": reservation["reservation_id"]},
                            "UpdateExpression": "SET #s = :to, ended_at = :now_iso, updated_at = :now_iso",
                            "ConditionExpression": condition,
                            "ExpressionAttributeNames": {"#s": "status"},
                            "ExpressionAttributeValues": values,
                        }
                    },
                    self.lock.release_item(reservation["user_id"], reservation["reservation_id"]),
                ]
            )
        except ClientError as exc:
            if is_condition_failure(exc) and 0 in failed_condition_indexes(exc):
                raise InvalidTransition(reservation["reservation_id"]) from exc
            raise

    def ping(self) -> None:
        self.table.load()
