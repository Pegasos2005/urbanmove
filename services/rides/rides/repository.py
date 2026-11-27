"""Tabla `urbanmove-rides` (clave `ride_id`, GSI `user-index`: user_id + started_at)."""

from typing import Any

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from urbanmove_common.dynamo import (
    failed_condition_indexes,
    from_dynamo,
    is_condition_failure,
    to_dynamo,
)
from urbanmove_common.locks import UserLock

STARTING, IN_PROGRESS, FINISHED = "STARTING", "IN_PROGRESS", "FINISHED"


class InvalidTransition(Exception):
    pass


class RideRepository:
    def __init__(self, table) -> None:
        self.table = table
        self.client = table.meta.client
        self.lock = UserLock(table, "ride_id", self._is_active)

    def _is_active(self, ride_id: str) -> bool | None:
        ride = self.get(ride_id)
        return None if ride is None else ride["status"] in (STARTING, IN_PROGRESS)

    def create(self, item: dict[str, Any]) -> None:
        self.table.put_item(
            Item=to_dynamo(item), ConditionExpression="attribute_not_exists(ride_id)"
        )

    def delete(self, ride_id: str) -> None:
        self.table.delete_item(Key={"ride_id": ride_id})

    def get(self, ride_id: str) -> dict[str, Any] | None:
        item = self.table.get_item(Key={"ride_id": ride_id}, ConsistentRead=True)
        return from_dynamo(item["Item"]) if "Item" in item else None

    def list_by_user(self, user_id: str, status: str | None = None) -> list[dict[str, Any]]:
        items = self.table.query(
            IndexName="user-index",
            KeyConditionExpression=Key("user_id").eq(user_id),
            ScanIndexForward=False,
        ).get("Items", [])
        rides = from_dynamo(items)
        return [r for r in rides if status is None or r["status"] == status]

    def update(self, ride_id: str, expected: str, changes: dict[str, Any]) -> dict[str, Any]:
        changes = to_dynamo(changes)
        try:
            result = self.table.update_item(
                Key={"ride_id": ride_id},
                UpdateExpression="SET " + ", ".join(f"#{k} = :{k}" for k in changes),
                ConditionExpression="#status = :expected",
                ExpressionAttributeNames={"#status": "status", **{f"#{k}": k for k in changes}},
                ExpressionAttributeValues={
                    ":expected": expected,
                    **{f":{k}": v for k, v in changes.items()},
                },
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if is_condition_failure(exc):
                raise InvalidTransition(ride_id) from exc
            raise
        return from_dynamo(result["Attributes"])

    def finish(self, ride: dict[str, Any], changes: dict[str, Any]) -> None:
        """IN_PROGRESS -> FINISHED y liberación del bloqueo del usuario, de forma atómica."""
        changes = to_dynamo({**changes, "status": FINISHED})
        try:
            self.client.transact_write_items(
                TransactItems=[
                    {
                        "Update": {
                            "TableName": self.table.name,
                            "Key": {"ride_id": ride["ride_id"]},
                            "UpdateExpression": "SET " + ", ".join(f"#{k} = :{k}" for k in changes),
                            "ConditionExpression": "#status = :expected",
                            "ExpressionAttributeNames": {f"#{k}": k for k in changes},
                            "ExpressionAttributeValues": {
                                ":expected": IN_PROGRESS,
                                **{f":{k}": v for k, v in changes.items()},
                            },
                        }
                    },
                    self.lock.release_item(ride["user_id"], ride["ride_id"]),
                ]
            )
        except ClientError as exc:
            if is_condition_failure(exc) and 0 in failed_condition_indexes(exc):
                raise InvalidTransition(ride["ride_id"]) from exc
            raise

    def ping(self) -> None:
        self.table.load()
