"""Microservicio Historial.

Servicio independiente que construye el histórico consumiendo eventos de dominio
(cola `history-events`). No consulta a otros servicios ni comparte tablas.

Tabla `urbanmove-history`:
- `entity_key` (HASH): `USER#<id>` o `VEHICLE#<id>`
- `sk` (RANGE): `<timestamp>#<event_id>` -> orden cronológico y clave idempotente
- GSI `correlation-index` (`correlation_id`, `sk`) para reconstruir un flujo completo.
"""

import logging
import os
from functools import lru_cache
from typing import Any

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError
from fastapi import Depends, Query
from pydantic import BaseModel

from urbanmove_common.auth import Principal, Role, ensure_self_or_admin, require_roles
from urbanmove_common.consumer import EventConsumer
from urbanmove_common.dynamo import from_dynamo, is_condition_failure, to_dynamo
from urbanmove_common.service import create_app, dynamodb_table

SERVICE = "history"
logger = logging.getLogger(SERVICE)

# Eventos que el historial registra (ver docs/events/catalogo.md, cola history-events).
HISTORY_EVENTS = [
    "UserRegistered",
    "VehiclePurchased",
    "VehicleRetired",
    "VehicleStatusChanged",
    "VehicleReserved",
    "ReservationConfirmed",
    "ReservationCancelled",
    "ReservationExpired",
    "RideStarted",
    "RideFinished",
    "IncidentReported",
    "VehicleBatteryLow",
    "VehicleMaintenanceRequired",
    "MaintenanceOrderCreated",
    "VehicleWithdrawnForMaintenance",
    "MaintenanceTaskStarted",
    "MaintenanceTaskCompleted",
    "VehicleReturnedToService",
    "RelocationOrderCreated",
    "RelocationOrderStatusChanged",
    "RelocationOrderCompleted",
]


class HistoryEntry(BaseModel):
    entity_key: str
    event_type: str
    event_id: str
    timestamp: str
    source: str
    correlation_id: str
    data: dict[str, Any]


class HistoryRepository:
    def __init__(self, table) -> None:
        self.table = table

    def record(self, event: dict[str, Any]) -> int:
        """Guarda el evento en la línea temporal de cada entidad implicada. Idempotente."""
        data = event.get("data", {})
        keys = []
        if data.get("user_id"):
            keys.append(f"USER#{data['user_id']}")
        if data.get("vehicle_id"):
            keys.append(f"VEHICLE#{data['vehicle_id']}")
        keys += [f"VEHICLE#{v}" for v in data.get("vehicle_ids", [])]
        written = 0
        for entity_key in keys:
            try:
                self.table.put_item(
                    Item=to_dynamo(
                        {
                            "entity_key": entity_key,
                            "sk": f"{event['timestamp']}#{event['event_id']}",
                            "event_type": event["event_type"],
                            "event_id": event["event_id"],
                            "timestamp": event["timestamp"],
                            "source": event["source"],
                            "correlation_id": event["correlation_id"],
                            "data": data,
                        }
                    ),
                    ConditionExpression="attribute_not_exists(sk)",
                )
                written += 1
            except ClientError as exc:
                if not is_condition_failure(exc):
                    raise
        return written

    def timeline(
        self,
        entity_key: str,
        event_type: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        condition = Key("entity_key").eq(entity_key)
        if date_from or date_to:
            condition &= Key("sk").between(date_from or "0", (date_to or "9") + "~")
        items = self.table.query(
            KeyConditionExpression=condition, ScanIndexForward=False, Limit=limit
        ).get("Items", [])
        entries = from_dynamo(items)
        return [e for e in entries if event_type is None or e["event_type"] == event_type]

    def by_correlation(self, correlation_id: str) -> list[dict[str, Any]]:
        items = self.table.query(
            IndexName="correlation-index",
            KeyConditionExpression=Key("correlation_id").eq(correlation_id),
        ).get("Items", [])
        return from_dynamo(items)

    def ping(self) -> None:
        self.table.load()


@lru_cache
def get_repository() -> HistoryRepository:
    return HistoryRepository(dynamodb_table("HISTORY_TABLE", "urbanmove-history"))


def make_handlers(repo: HistoryRepository) -> dict:
    def record(event: dict[str, Any]) -> None:
        repo.record(event)

    return dict.fromkeys(HISTORY_EVENTS, record)


def build_consumer() -> EventConsumer:
    queue = os.environ.get("CONSUMER_QUEUE", "history-events")
    return EventConsumer(queue, make_handlers(get_repository()))


app = create_app(
    SERVICE,
    "UrbanMove - Historial",
    "Histórico de reservas, viajes, incidencias, mantenimiento y operaciones, construido a partir de eventos.",
    readiness_check=lambda: get_repository().ping(),
    consumer_factory=build_consumer,
)


@app.get("/history/users/{user_id}", response_model=list[HistoryEntry], tags=["history"])
def user_history(
    user_id: str,
    event_type: str | None = Query(default=None, alias="type"),
    date_from: str | None = Query(default=None, alias="from"),
    date_to: str | None = Query(default=None, alias="to"),
    limit: int = Query(default=100, ge=1, le=500),
    principal: Principal = Depends(require_roles(Role.USER, Role.MAINTENANCE)),
    repo: HistoryRepository = Depends(get_repository),
):
    if principal.role == Role.USER:
        ensure_self_or_admin(principal, user_id)
    return repo.timeline(f"USER#{user_id}", event_type, date_from, date_to, limit)


@app.get("/history/vehicles/{vehicle_id}", response_model=list[HistoryEntry], tags=["history"])
def vehicle_history(
    vehicle_id: str,
    event_type: str | None = Query(default=None, alias="type"),
    date_from: str | None = Query(default=None, alias="from"),
    date_to: str | None = Query(default=None, alias="to"),
    limit: int = Query(default=100, ge=1, le=500),
    _: Principal = Depends(require_roles(Role.MAINTENANCE)),
    repo: HistoryRepository = Depends(get_repository),
):
    return repo.timeline(f"VEHICLE#{vehicle_id}", event_type, date_from, date_to, limit)


@app.get(
    "/history/correlation/{correlation_id}", response_model=list[HistoryEntry], tags=["history"]
)
def correlation_history(
    correlation_id: str,
    _: Principal = Depends(require_roles(Role.ADMIN)),
    repo: HistoryRepository = Depends(get_repository),
):
    """Todos los eventos de un mismo flujo, para diagnóstico extremo a extremo."""
    entries = repo.by_correlation(correlation_id)
    # Un evento aparece una vez por entidad; se deduplica por event_id.
    unique = {e["event_id"]: e for e in entries}
    return sorted(unique.values(), key=lambda e: e["timestamp"])
