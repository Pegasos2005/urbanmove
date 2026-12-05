"""Tabla `urbanmove-relocation` (clave `order_id`).

Cada cambio de estado de una orden es una escritura condicional sobre su estado actual. La regla
"una orden abierta por zona destino" se garantiza con un `ZoneLock` en la misma tabla
(`order_id = "ZONELOCK#<target_zone_id>"`), que se libera en la misma transacción que cierra la
orden (`COMPLETED` o `CANCELLED`).
"""

import time
from datetime import UTC, datetime
from typing import Any

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

from urbanmove_common.dynamo import (
    failed_condition_indexes,
    from_dynamo,
    is_condition_failure,
    to_dynamo,
)
from urbanmove_common.locks import ZoneLock

CREATED, ASSIGNED, IN_PROGRESS, COMPLETED, CANCELLED = (
    "CREATED",
    "ASSIGNED",
    "IN_PROGRESS",
    "COMPLETED",
    "CANCELLED",
)
ACTIVE = (CREATED, ASSIGNED, IN_PROGRESS)
STATUSES = (*ACTIVE, COMPLETED, CANCELLED)

# Tras este tiempo, una reserva de inicio (`start_claim`) abandonada puede reemplazarse.
CLAIM_STALE_SECONDS = 60


class InvalidTransition(Exception):
    pass


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


class RelocationRepository:
    def __init__(self, table) -> None:
        self.table = table
        self.client = table.meta.client
        self.lock = ZoneLock(table, "order_id", self._is_active)

    def _is_active(self, order_id: str) -> bool | None:
        order = self.get(order_id)
        return None if order is None else order["status"] in ACTIVE

    def create(self, item: dict[str, Any]) -> None:
        self.table.put_item(
            Item=to_dynamo(item), ConditionExpression="attribute_not_exists(order_id)"
        )

    def get(self, order_id: str) -> dict[str, Any] | None:
        item = self.table.get_item(Key={"order_id": order_id}, ConsistentRead=True).get("Item")
        # Los ítems de bloqueo comparten tabla pero no son órdenes (no tienen target_zone_id).
        if item is None or "target_zone_id" not in item:
            return None
        return from_dynamo(item)

    def list(self, status: str | None = None) -> list[dict[str, Any]]:
        """Órdenes (más recientes primero). Scan: hay pocas órdenes de recolocación activas."""
        condition = Attr("target_zone_id").exists()
        if status:
            condition &= Attr("status").eq(status)
        kwargs: dict[str, Any] = {"FilterExpression": condition}
        items = []
        while True:
            page = self.table.scan(**kwargs)
            items.extend(page.get("Items", []))
            if "LastEvaluatedKey" not in page:
                break
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        return sorted(from_dynamo(items), key=lambda o: o["created_at"], reverse=True)

    def update(
        self,
        order_id: str,
        from_statuses: tuple[str, ...],
        set_fields: dict[str, Any] | None = None,
        *,
        remove: tuple[str, ...] = (),
        condition: str | None = None,
        values: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Actualiza la orden si su estado está en `from_statuses` (y se cumple `condition`)."""
        update, cond, names, attr_values = self._expression(
            from_statuses, set_fields or {}, remove, values
        )
        if condition:
            cond += f" AND {condition}"
        try:
            result = self.table.update_item(
                Key={"order_id": order_id},
                UpdateExpression=update,
                ConditionExpression=cond,
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=to_dynamo(attr_values),
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if is_condition_failure(exc):
                raise InvalidTransition(order_id) from exc
            raise
        return from_dynamo(result["Attributes"])

    def claim_start(self, order_id: str, claim_id: str, from_statuses: tuple[str, ...]) -> None:
        """Reserva el inicio de la orden para una sola petición antes de retirar vehículos.

        Evita que dos `start` concurrentes retiren vehículos para la misma orden. Una reserva
        con más de `CLAIM_STALE_SECONDS` (la petición murió a medias) puede reemplazarse.
        """
        self.update(
            order_id,
            from_statuses,
            {"start_claim": claim_id, "start_claimed_at": int(time.time())},
            condition="(attribute_not_exists(start_claim) OR start_claimed_at < :stale)",
            values={":stale": int(time.time()) - CLAIM_STALE_SECONDS},
        )

    def release_claim(self, order_id: str, claim_id: str) -> None:
        try:
            self.table.update_item(
                Key={"order_id": order_id},
                UpdateExpression="REMOVE start_claim, start_claimed_at",
                ConditionExpression="start_claim = :c",
                ExpressionAttributeValues={":c": claim_id},
            )
        except ClientError as exc:
            if not is_condition_failure(exc):
                raise

    def close(
        self, order: dict[str, Any], from_statuses: tuple[str, ...], set_fields: dict[str, Any]
    ) -> dict[str, Any]:
        """Pasa la orden a un estado terminal y libera el bloqueo de la zona atómicamente."""
        update, condition, names, values = self._expression(from_statuses, set_fields)
        try:
            self.client.transact_write_items(
                TransactItems=[
                    {
                        "Update": {
                            "TableName": self.table.name,
                            "Key": {"order_id": order["order_id"]},
                            "UpdateExpression": update,
                            "ConditionExpression": condition,
                            "ExpressionAttributeNames": names,
                            "ExpressionAttributeValues": to_dynamo(values),
                        }
                    },
                    self.lock.release_item(order["target_zone_id"], order["order_id"]),
                ]
            )
        except ClientError as exc:
            if is_condition_failure(exc) and 0 in failed_condition_indexes(exc):
                raise InvalidTransition(order["order_id"]) from exc
            raise
        return self.get(order["order_id"])

    @staticmethod
    def _expression(
        from_statuses: tuple[str, ...],
        set_fields: dict[str, Any],
        remove: tuple[str, ...] = (),
        values: dict[str, Any] | None = None,
    ):
        """(UpdateExpression, condición de estado, nombres, valores)."""
        fields = {**set_fields, "updated_at": now_iso()}
        names: dict[str, str] = {"#s": "status"}
        attr_values: dict[str, Any] = dict(values or {})
        sets = []
        for i, (name, value) in enumerate(fields.items()):
            names[f"#f{i}"] = name
            attr_values[f":f{i}"] = value
            sets.append(f"#f{i} = :f{i}")
        update = "SET " + ", ".join(sets)
        if remove:
            update += " REMOVE " + ", ".join(remove)
        placeholders = []
        for i, s in enumerate(from_statuses):
            attr_values[f":from{i}"] = s
            placeholders.append(f":from{i}")
        return update, f"#s IN ({', '.join(placeholders)})", names, attr_values

    def ping(self) -> None:
        self.table.load()
