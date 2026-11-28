"""Tabla `urbanmove-availability` (clave `vehicle_id`, GSI `zone-index`: zone_id + status).

Ítem: `vehicle_id`, `vehicle_type`, `zone_id`, `status`, `reservation_id?`, `reserved_by?`,
`ride_id?`, `maintenance_flag`, `reason?`, `related_id?`, `updated_at`.

Cada transición es **una única** `update_item` con `ConditionExpression` sobre el estado actual
(ADR-0001): DynamoDB serializa las escrituras sobre el mismo ítem, así que dos peticiones
concurrentes nunca aplican transiciones incompatibles.
"""

import re
from collections import Counter, defaultdict
from datetime import UTC, datetime
from typing import Any

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from availability.transitions import AVAILABLE, IN_USE, RESERVED, Transition
from urbanmove_common.dynamo import from_dynamo, is_condition_failure, to_dynamo


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


class TransitionRejected(Exception):
    """La condición sobre el estado actual no se cumplió. `current` es None si no existe."""

    def __init__(self, vehicle_id: str, current: dict[str, Any] | None) -> None:
        super().__init__(f"Transición rechazada para {vehicle_id}")
        self.vehicle_id = vehicle_id
        self.current = current


class AvailabilityRepository:
    def __init__(self, table) -> None:
        self.table = table

    # ------------------------------------------------------------------ lectura

    def get(self, vehicle_id: str) -> dict[str, Any] | None:
        item = self.table.get_item(Key={"vehicle_id": vehicle_id}, ConsistentRead=True)
        return from_dynamo(item["Item"]) if "Item" in item else None

    def list_available(self, zone_id: str, vehicle_type: str | None = None) -> list[dict]:
        kwargs: dict[str, Any] = {
            "IndexName": "zone-index",
            "KeyConditionExpression": Key("zone_id").eq(zone_id) & Key("status").eq(AVAILABLE),
        }
        if vehicle_type:
            kwargs["FilterExpression"] = Attr("vehicle_type").eq(vehicle_type)
        return sorted(self._paginate(self.table.query, kwargs), key=lambda i: i["vehicle_id"])

    def list_by_status(self, status: str | None = None) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {}
        if status:
            kwargs["FilterExpression"] = Attr("status").eq(status)
        return sorted(self._paginate(self.table.scan, kwargs), key=lambda i: i["vehicle_id"])

    def summary(self) -> dict[str, Any]:
        """Conteo por zona y estado (scan; la flota es de decenas/cientos de vehículos)."""
        by_zone: dict[str, Counter] = defaultdict(Counter)
        by_status: Counter = Counter()
        items = self.list_by_status()
        for item in items:
            by_zone[item["zone_id"]][item["status"]] += 1
            by_status[item["status"]] += 1
        return {
            "total": len(items),
            "by_status": dict(sorted(by_status.items())),
            "by_zone": {z: dict(sorted(c.items())) for z, c in sorted(by_zone.items())},
        }

    def _paginate(self, operation, kwargs: dict[str, Any]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        while True:
            page = operation(**kwargs)
            items.extend(page.get("Items", []))
            if "LastEvaluatedKey" not in page:
                return from_dynamo(items)
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]

    # ------------------------------------------------------------------ escritura

    def create(self, item: dict[str, Any]) -> bool:
        """T1: crea el vehículo si no existe. False si ya existía (evento duplicado)."""
        try:
            self.table.put_item(
                Item=to_dynamo(item), ConditionExpression="attribute_not_exists(vehicle_id)"
            )
        except ClientError as exc:
            if is_condition_failure(exc):
                return False
            raise
        return True

    def apply(
        self,
        vehicle_id: str,
        transition: Transition,
        *,
        set_fields: dict[str, Any] | None = None,
        remove: tuple[str, ...] = (),
        condition: str | None = None,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Aplica `transition` con una escritura condicional. Devuelve (antes, después).

        `condition`/`values` añaden requisitos (p. ej. `reservation_id = :rid`); los
        atributos se referencian como `#<nombre>`.
        """
        fields = {**(set_fields or {}), "status": transition.target, "updated_at": now_iso()}
        attrs = set(fields) | set(remove) | {"vehicle_id"}
        expr_values: dict[str, Any] = {f":v_{k}": v for k, v in fields.items()}
        sources = [f":src{i}" for i in range(len(transition.sources))]
        expr_values.update(dict(zip(sources, transition.sources, strict=True)))

        conditions = ["attribute_exists(#vehicle_id)", f"#status IN ({', '.join(sources)})"]
        if transition.source_reason:
            conditions.append("#reason = :src_reason")
            expr_values[":src_reason"] = transition.source_reason
            attrs.add("reason")
        if condition:
            conditions.append(f"({condition})")
            expr_values.update(values or {})
            attrs |= _referenced_names(condition)

        update = "SET " + ", ".join(f"#{k} = :v_{k}" for k in fields)
        if remove:
            update += " REMOVE " + ", ".join(f"#{k}" for k in remove)
        try:
            result = self.table.update_item(
                Key={"vehicle_id": vehicle_id},
                UpdateExpression=update,
                ConditionExpression=" AND ".join(conditions),
                ExpressionAttributeNames={f"#{a}": a for a in attrs},
                ExpressionAttributeValues=to_dynamo(expr_values),
                ReturnValues="ALL_OLD",
            )
        except ClientError as exc:
            if is_condition_failure(exc):
                raise TransitionRejected(vehicle_id, self.get(vehicle_id)) from exc
            raise
        before = from_dynamo(result["Attributes"])
        after = {k: v for k, v in {**before, **fields}.items() if k not in remove}
        return before, after

    def set_maintenance_flag(self, vehicle_id: str, reason: str) -> bool:
        """Marca la alerta pendiente si el vehículo está RESERVED o IN_USE (no cambia el estado)."""
        try:
            self.table.update_item(
                Key={"vehicle_id": vehicle_id},
                UpdateExpression="SET maintenance_flag = :t, flag_reason = :r, updated_at = :now",
                ConditionExpression="#s IN (:reserved, :in_use)",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":t": True,
                    ":r": reason,
                    ":now": now_iso(),
                    ":reserved": RESERVED,
                    ":in_use": IN_USE,
                },
            )
        except ClientError as exc:
            if is_condition_failure(exc):
                return False
            raise
        return True

    def ping(self) -> None:
        self.table.load()


def _referenced_names(expression: str) -> set[str]:
    """Nombres de atributo `#x` usados en una expresión."""
    return set(re.findall(r"#(\w+)", expression))
