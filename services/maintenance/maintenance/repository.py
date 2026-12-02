"""Tabla `urbanmove-maintenance` (clave `order_id`, GSI `vehicle-index`: `vehicle_id` + `created_at`).

Cada cambio de estado de una orden es una escritura condicional sobre su estado actual. La regla
"una orden abierta por vehículo" se garantiza con un `VehicleLock` en la misma tabla
(`order_id = "VEHICLELOCK#<vehicle_id>"`), que se libera en la misma transacción que cierra la
orden (`COMPLETED` o `CANCELLED`).
"""

from datetime import UTC, datetime
from typing import Any

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from urbanmove_common.dynamo import (
    failed_condition_indexes,
    from_dynamo,
    is_condition_failure,
    to_dynamo,
)
from urbanmove_common.locks import VehicleLock

OPEN, ASSIGNED, IN_PROGRESS, COMPLETED, CANCELLED = (
    "OPEN",
    "ASSIGNED",
    "IN_PROGRESS",
    "COMPLETED",
    "CANCELLED",
)
ACTIVE = (OPEN, ASSIGNED, IN_PROGRESS)
STATUSES = (*ACTIVE, COMPLETED, CANCELLED)


class InvalidTransition(Exception):
    pass


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


class MaintenanceRepository:
    def __init__(self, table) -> None:
        self.table = table
        self.client = table.meta.client
        self.lock = VehicleLock(table, "order_id", self._is_active)

    def _is_active(self, order_id: str) -> bool | None:
        order = self.get(order_id)
        return None if order is None else order["status"] in ACTIVE

    def create(self, item: dict[str, Any]) -> None:
        self.table.put_item(
            Item=to_dynamo(item), ConditionExpression="attribute_not_exists(order_id)"
        )

    def get(self, order_id: str) -> dict[str, Any] | None:
        item = self.table.get_item(Key={"order_id": order_id}, ConsistentRead=True).get("Item")
        # Los ítems de bloqueo comparten tabla pero no son órdenes (no tienen vehicle_id).
        if item is None or "vehicle_id" not in item:
            return None
        return from_dynamo(item)

    def list(self, status: str | None = None, vehicle_id: str | None = None) -> list[dict]:
        if vehicle_id:
            items = self.table.query(
                IndexName="vehicle-index",
                KeyConditionExpression=Key("vehicle_id").eq(vehicle_id),
                ScanIndexForward=False,
            ).get("Items", [])
            orders = from_dynamo(items)
        else:
            condition = Attr("vehicle_id").exists()
            kwargs: dict[str, Any] = {"FilterExpression": condition}
            items = []
            while True:
                page = self.table.scan(**kwargs)
                items.extend(page.get("Items", []))
                if "LastEvaluatedKey" not in page:
                    break
                kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
            orders = sorted(from_dynamo(items), key=lambda o: o["created_at"], reverse=True)
        return [o for o in orders if status is None or o["status"] == status]

    def add_reason(self, order_id: str, reason: str) -> bool:
        """Añade un motivo a una orden activa. False si ya lo tenía o la orden no está activa."""
        try:
            self.table.update_item(
                Key={"order_id": order_id},
                UpdateExpression="SET reasons = list_append(reasons, :new), updated_at = :now",
                ConditionExpression=(
                    "#s IN (:open, :assigned, :in_progress) AND NOT contains(reasons, :reason)"
                ),
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":new": [reason],
                    ":reason": reason,
                    ":now": now_iso(),
                    ":open": OPEN,
                    ":assigned": ASSIGNED,
                    ":in_progress": IN_PROGRESS,
                },
            )
        except ClientError as exc:
            if is_condition_failure(exc):
                return False
            raise
        return True

    def update(
        self,
        order_id: str,
        from_statuses: tuple[str, ...],
        *,
        set_fields: dict[str, Any] | None = None,
        remove: tuple[str, ...] = (),
        condition: str | None = None,
        values: dict[str, Any] | None = None,
        set_expressions: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Actualiza la orden si su estado está en `from_statuses` (y se cumple `condition`)."""
        update, cond, names, attr_values = self._expression(
            from_statuses, set_fields, remove, set_expressions, values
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

    def close(
        self,
        order: dict[str, Any],
        from_statuses: tuple[str, ...],
        *,
        set_fields: dict[str, Any],
        condition: str | None = None,
    ) -> dict[str, Any]:
        """Pasa la orden a un estado terminal y libera el bloqueo del vehículo atómicamente."""
        update, cond, names, attr_values = self._expression(from_statuses, set_fields, (), (), None)
        if condition:
            cond += f" AND {condition}"
        try:
            self.client.transact_write_items(
                TransactItems=[
                    {
                        "Update": {
                            "TableName": self.table.name,
                            "Key": {"order_id": order["order_id"]},
                            "UpdateExpression": update,
                            "ConditionExpression": cond,
                            "ExpressionAttributeNames": names,
                            "ExpressionAttributeValues": to_dynamo(attr_values),
                        }
                    },
                    self.lock.release_item(order["vehicle_id"], order["order_id"]),
                ]
            )
        except ClientError as exc:
            if is_condition_failure(exc) and 0 in failed_condition_indexes(exc):
                raise InvalidTransition(order["order_id"]) from exc
            raise
        return self.get(order["order_id"])

    @staticmethod
    def _expression(from_statuses, set_fields, remove, set_expressions, values):
        """(UpdateExpression, condición de estado, nombres, valores)."""
        fields = {**(set_fields or {}), "updated_at": now_iso()}
        names: dict[str, str] = {"#s": "status"}
        attr_values: dict[str, Any] = dict(values or {})
        sets = []
        for i, (name, value) in enumerate(fields.items()):
            names[f"#f{i}"] = name
            attr_values[f":f{i}"] = value
            sets.append(f"#f{i} = :f{i}")
        sets.extend(set_expressions)
        update = "SET " + ", ".join(sets)
        if remove:
            update += " REMOVE " + ", ".join(remove)
        placeholders = []
        for i, s in enumerate(from_statuses):
            attr_values[f":from{i}"] = s
            placeholders.append(f":from{i}")
        condition = f"#s IN ({', '.join(placeholders)})"
        return update, condition, names, attr_values

    def ping(self) -> None:
        self.table.load()
