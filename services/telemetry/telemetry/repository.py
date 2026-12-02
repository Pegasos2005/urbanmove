"""Tablas de telemetry.

- `urbanmove-telemetry` (clave `vehicle_id`): última lectura de cada vehículo (`battery_pct`,
  `km_total`, `uses_since_revision`, `location`, `zone_id`, `updated_at`) y un `version` para
  escrituras optimistas.
- `urbanmove-incidents` (clave `incident_id`, GSI `vehicle-index`: `vehicle_id` + `created_at`).
- `urbanmove-telemetry-processed` (clave `event_id`): eventos ya aplicados.

Restar batería o sumar km no es idempotente, así que cada cambio provocado por un evento se
escribe en **una transacción** junto con la marca del `event_id` en la tabla de procesados: si
el evento llega duplicado, la transacción se cancela y la lectura no cambia dos veces.
"""

import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from urbanmove_common.consumer import ProcessedEvents
from urbanmove_common.dynamo import (
    failed_condition_indexes,
    from_dynamo,
    is_condition_failure,
    to_dynamo,
)

OPEN, RESOLVED = "OPEN", "RESOLVED"

# Reintentos de lectura + escritura optimista cuando la lectura cambia entre ambas.
WRITE_ATTEMPTS = 5


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def initial_reading(vehicle_id: str) -> dict[str, Any]:
    """Lectura de un vehículo nuevo: batería 100 %, 0 km, 0 usos."""
    return {
        "vehicle_id": vehicle_id,
        "battery_pct": 100,
        "km_total": 0,
        "uses_since_revision": 0,
        "location": None,
        "zone_id": None,
        "vehicle_type": None,
        "version": 0,
    }


class DuplicateEvent(Exception):
    pass


class TelemetryRepository:
    def __init__(self, table, processed_table) -> None:
        self.table = table
        self.processed_table = processed_table
        self.client = table.meta.client

    def get(self, vehicle_id: str) -> dict[str, Any] | None:
        item = self.table.get_item(Key={"vehicle_id": vehicle_id}, ConsistentRead=True)
        return from_dynamo(item["Item"]) if "Item" in item else None

    def list(self) -> list[dict[str, Any]]:
        return _scan(self.table)

    def create(self, item: dict[str, Any]) -> bool:
        """Crea la lectura inicial. False si ya existía (idempotente)."""
        item = {**initial_reading(item["vehicle_id"]), **item, "updated_at": now_iso()}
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
        change: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        event_id: str | None = None,
        event_type: str | None = None,
    ) -> dict[str, Any]:
        """Aplica `change(lectura) -> campos nuevos` con escritura optimista.

        Si el vehículo aún no tiene lectura se parte de `initial_reading`. Con `event_id`, la
        escritura y la marca de evento procesado van en la misma transacción; si el evento ya
        estaba aplicado lanza `DuplicateEvent` y no cambia nada.
        """
        for _ in range(WRITE_ATTEMPTS):
            current = self.get(vehicle_id)
            base = current or initial_reading(vehicle_id)
            new = {**base, **change(dict(base))}
            new.update(vehicle_id=vehicle_id, version=base["version"] + 1, updated_at=now_iso())
            put: dict[str, Any] = {"TableName": self.table.name, "Item": to_dynamo(new)}
            if current is None:
                put["ConditionExpression"] = "attribute_not_exists(vehicle_id)"
            else:
                put["ConditionExpression"] = "version = :v"
                put["ExpressionAttributeValues"] = {":v": base["version"]}
            items = [{"Put": put}]
            if event_id:
                items.append(
                    {
                        "Put": {
                            "TableName": self.processed_table.name,
                            "Item": {
                                "event_id": event_id,
                                "event_type": event_type or "?",
                                "expires_at": int(time.time()) + ProcessedEvents.TTL_SECONDS,
                            },
                            "ConditionExpression": "attribute_not_exists(event_id)",
                        }
                    }
                )
            try:
                self.client.transact_write_items(TransactItems=items)
            except ClientError as exc:
                if not is_condition_failure(exc):
                    raise
                if 1 in failed_condition_indexes(exc):
                    raise DuplicateEvent(event_id) from exc
                continue  # otra escritura se adelantó: se relee y se recalcula
            return from_dynamo(new)
        raise RuntimeError(f"No se pudo actualizar la telemetría de {vehicle_id}")

    def ping(self) -> None:
        self.table.load()


class IncidentRepository:
    def __init__(self, table) -> None:
        self.table = table

    def create(self, item: dict[str, Any]) -> None:
        self.table.put_item(
            Item=to_dynamo(item), ConditionExpression="attribute_not_exists(incident_id)"
        )

    def list(self, vehicle_id: str | None = None, status: str | None = None) -> list[dict]:
        if vehicle_id:
            items = from_dynamo(
                self.table.query(
                    IndexName="vehicle-index",
                    KeyConditionExpression=Key("vehicle_id").eq(vehicle_id),
                    ScanIndexForward=False,
                ).get("Items", [])
            )
            return [i for i in items if status is None or i["status"] == status]
        items = _scan(self.table, Attr("status").eq(status) if status else None)
        return sorted(items, key=lambda i: i["created_at"], reverse=True)

    def resolve_open(self, vehicle_id: str, order_id: str | None) -> int:
        """Marca como resueltas las incidencias abiertas del vehículo. Idempotente."""
        resolved = 0
        for incident in self.list(vehicle_id, OPEN):
            try:
                self.table.update_item(
                    Key={"incident_id": incident["incident_id"]},
                    UpdateExpression="SET #s = :resolved, resolved_at = :now, resolved_by = :order",
                    ConditionExpression="#s = :open",
                    ExpressionAttributeNames={"#s": "status"},
                    ExpressionAttributeValues={
                        ":resolved": RESOLVED,
                        ":open": OPEN,
                        ":now": now_iso(),
                        ":order": order_id,
                    },
                )
                resolved += 1
            except ClientError as exc:
                if not is_condition_failure(exc):
                    raise
        return resolved


def _scan(table, filter_expression=None) -> list[dict[str, Any]]:
    kwargs: dict[str, Any] = {}
    if filter_expression is not None:
        kwargs["FilterExpression"] = filter_expression
    items: list[dict[str, Any]] = []
    while True:
        page = table.scan(**kwargs)
        items.extend(page.get("Items", []))
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    return from_dynamo(items)
