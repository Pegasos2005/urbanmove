"""Microservicio Telemetría: batería, kilómetros, usos e incidencias de cada vehículo.

- Mantiene la última lectura de cada vehículo a partir de eventos (cola `telemetry-events`):
  `VehiclePurchased` (lectura inicial), `RideFinished` (consumo, km y usos),
  `MaintenanceTaskCompleted` (recarga o revisión) y `VehicleReturnedToService`.
- Tras cada cambio publica `TelemetryReported`, que analiza `maintenance-detector`.
- Restar batería no es idempotente: el consumidor usa `ProcessedEvents` y además cada cambio se
  escribe en una transacción con la marca del `event_id` (ver `repository.py`).
- Recoge las incidencias de usuarios y técnicos (`IncidentReported`).
"""

import logging
import os
import uuid
from functools import lru_cache
from typing import Any, Literal

from fastapi import Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from telemetry.repository import (
    OPEN,
    DuplicateEvent,
    IncidentRepository,
    TelemetryRepository,
    now_iso,
)
from urbanmove_common.auth import Principal, Role, require_roles
from urbanmove_common.consumer import EventConsumer, ProcessedEvents
from urbanmove_common.events import EventPublisher, build_event
from urbanmove_common.service import create_app, dynamodb_table

SERVICE = "telemetry"
logger = logging.getLogger(SERVICE)

DEFAULT_DRAIN = {"BIKE": 0.5, "SCOOTER": 1.0}


def battery_drain_per_min(vehicle_type: str | None) -> float:
    """Consumo simulado en %/min (`BATTERY_DRAIN_BIKE`, `BATTERY_DRAIN_SCOOTER`)."""
    vtype = (vehicle_type or "BIKE").upper()
    return float(os.environ.get(f"BATTERY_DRAIN_{vtype}", DEFAULT_DRAIN.get(vtype, 1.0)))


def battery_low_threshold() -> float:
    return float(os.environ.get("BATTERY_LOW_THRESHOLD", "20"))


def uses_before_revision() -> int:
    return int(os.environ.get("USES_BEFORE_REVISION", "50"))


@lru_cache
def get_processed_table():
    return dynamodb_table("TELEMETRY_PROCESSED_TABLE", "urbanmove-telemetry-processed")


@lru_cache
def get_repository() -> TelemetryRepository:
    return TelemetryRepository(
        dynamodb_table("TELEMETRY_TABLE", "urbanmove-telemetry"), get_processed_table()
    )


@lru_cache
def get_incidents() -> IncidentRepository:
    return IncidentRepository(dynamodb_table("INCIDENTS_TABLE", "urbanmove-incidents"))


@lru_cache
def get_publisher() -> EventPublisher:
    return EventPublisher()


# ---------------------------------------------------------------------------- eventos


def publish(publisher, event_type: str, data: dict[str, Any]) -> None:
    """Publica tras persistir. Un fallo se registra con correlation_id (ver ADR-0002)."""
    try:
        publisher.publish(build_event(event_type, SERVICE, data))
    except Exception:
        logger.exception(
            "No se pudo publicar evento", extra={"extra_fields": {"event_type": event_type}}
        )


def publish_reading(publisher, reading: dict[str, Any]) -> None:
    publish(
        publisher,
        "TelemetryReported",
        {
            "vehicle_id": reading["vehicle_id"],
            "vehicle_type": reading.get("vehicle_type"),
            "battery_pct": reading["battery_pct"],
            "km_total": reading["km_total"],
            "uses_since_revision": reading["uses_since_revision"],
            "location": reading.get("location"),
            "zone_id": reading.get("zone_id"),
        },
    )


def make_handlers(repo: TelemetryRepository, incidents: IncidentRepository, publisher) -> dict:
    def apply(event: dict[str, Any], change) -> dict[str, Any] | None:
        try:
            return repo.apply(
                event["data"]["vehicle_id"],
                change,
                event_id=event.get("event_id"),
                event_type=event.get("event_type"),
            )
        except DuplicateEvent:
            logger.info(
                "Evento ya aplicado; se ignora",
                extra={"extra_fields": {"event_id": event.get("event_id")}},
            )
            return None

    def on_vehicle_purchased(event: dict[str, Any]) -> None:
        data = event["data"]
        repo.create(
            {
                "vehicle_id": data["vehicle_id"],
                "vehicle_type": data.get("type"),
                "zone_id": data.get("initial_zone_id"),
            }
        )

    def on_ride_finished(event: dict[str, Any]) -> None:
        data = event["data"]
        drain = float(data.get("duration_min") or 0) * battery_drain_per_min(
            data.get("vehicle_type")
        )

        def change(r: dict[str, Any]) -> dict[str, Any]:
            return {
                "battery_pct": round(max(0.0, float(r["battery_pct"]) - drain), 2),
                "km_total": round(float(r["km_total"]) + float(data.get("distance_km") or 0), 3),
                "uses_since_revision": int(r["uses_since_revision"]) + 1,
                "zone_id": data.get("destination_zone_id") or r.get("zone_id"),
                "vehicle_type": data.get("vehicle_type") or r.get("vehicle_type"),
            }

        reading = apply(event, change)
        if reading:
            publish_reading(publisher, reading)

    def on_task_completed(event: dict[str, Any]) -> None:
        task_type = event["data"].get("task_type")
        if task_type == "CHARGE":
            reading = apply(event, lambda r: {"battery_pct": 100})
        elif task_type in ("REPAIR", "INSPECTION"):
            reading = apply(event, lambda r: {"uses_since_revision": 0})
        else:
            logger.warning("Tipo de tarea desconocido: %s", task_type)
            return
        if reading:
            publish_reading(publisher, reading)

    def on_returned_to_service(event: dict[str, Any]) -> None:
        data = event["data"]
        incidents.resolve_open(data["vehicle_id"], data.get("order_id"))
        reading = apply(event, lambda r: {"zone_id": data.get("zone_id") or r.get("zone_id")})
        if reading:
            publish_reading(publisher, reading)

    return {
        "VehiclePurchased": on_vehicle_purchased,
        "RideFinished": on_ride_finished,
        "MaintenanceTaskCompleted": on_task_completed,
        "VehicleReturnedToService": on_returned_to_service,
    }


def build_consumer() -> EventConsumer:
    queue = os.environ.get("CONSUMER_QUEUE", "telemetry-events")
    return EventConsumer(
        queue,
        make_handlers(get_repository(), get_incidents(), get_publisher()),
        processed=ProcessedEvents(get_processed_table()),
    )


app = create_app(
    SERVICE,
    "UrbanMove - Telemetría",
    "Batería, kilómetros y usos de cada vehículo, alertas e incidencias.",
    readiness_check=lambda: get_repository().ping(),
    consumer_factory=build_consumer,
)


# ---------------------------------------------------------------------------- modelos


class Location(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class Reading(BaseModel):
    vehicle_id: str
    vehicle_type: str | None = None
    battery_pct: float
    km_total: float
    uses_since_revision: int
    location: Location | None = None
    zone_id: str | None = None
    updated_at: str


class ReadingReport(BaseModel):
    """Lectura simulada: solo se cambian los campos enviados."""

    battery_pct: float | None = Field(default=None, ge=0, le=100)
    km_total: float | None = Field(default=None, ge=0)
    uses_since_revision: int | None = Field(default=None, ge=0)
    location: Location | None = None


class Alert(BaseModel):
    vehicle_id: str
    reasons: list[Literal["BATTERY_LOW", "USAGE", "INCIDENT"]]
    battery_pct: float | None = None
    uses_since_revision: int | None = None
    zone_id: str | None = None
    open_incidents: list[str] = []


class IncidentCreate(BaseModel):
    vehicle_id: str = Field(min_length=1)
    kind: Literal["BREAKDOWN", "VANDALISM", "LOCKED", "MISSING", "OTHER"]
    description: str = Field(default="", max_length=500)


class Incident(BaseModel):
    incident_id: str
    vehicle_id: str
    kind: str
    description: str
    status: str
    reported_by: str
    reporter_role: str
    created_at: str
    resolved_at: str | None = None
    resolved_by: str | None = None


# ---------------------------------------------------------------------------- API


@app.get("/telemetry/alerts", response_model=list[Alert], tags=["telemetry"])
def alerts(
    _: Principal = Depends(require_roles(Role.MAINTENANCE)),
    repo: TelemetryRepository = Depends(get_repository),
    incidents: IncidentRepository = Depends(get_incidents),
):
    """Vehículos con batería bajo el umbral, usos ≥ umbral de revisión o incidencias abiertas."""
    threshold, max_uses = battery_low_threshold(), uses_before_revision()
    found: dict[str, dict[str, Any]] = {}

    def alert(vehicle_id: str, reading: dict[str, Any] | None) -> dict[str, Any]:
        if vehicle_id not in found:
            found[vehicle_id] = {"vehicle_id": vehicle_id, "reasons": [], "open_incidents": []}
            if reading:
                found[vehicle_id].update(
                    battery_pct=reading["battery_pct"],
                    uses_since_revision=reading["uses_since_revision"],
                    zone_id=reading.get("zone_id"),
                )
        return found[vehicle_id]

    readings = {r["vehicle_id"]: r for r in repo.list()}
    for r in readings.values():
        if r["battery_pct"] < threshold:
            alert(r["vehicle_id"], r)["reasons"].append("BATTERY_LOW")
        if r["uses_since_revision"] >= max_uses:
            alert(r["vehicle_id"], r)["reasons"].append("USAGE")
    for incident in incidents.list(status=OPEN):
        entry = alert(incident["vehicle_id"], readings.get(incident["vehicle_id"]))
        if "INCIDENT" not in entry["reasons"]:
            entry["reasons"].append("INCIDENT")
        entry["open_incidents"].append(incident["incident_id"])
    return sorted(found.values(), key=lambda a: a["vehicle_id"])


@app.post("/telemetry/{vehicle_id}", response_model=Reading, tags=["internal"])
def report_reading(
    vehicle_id: str,
    payload: ReadingReport,
    _: Principal = Depends(require_roles(Role.SERVICE)),
    repo: TelemetryRepository = Depends(get_repository),
    publisher=Depends(get_publisher),
):
    """Lectura simulada (dispositivo del vehículo o `scripts/simulate_telemetry.py`)."""
    fields = payload.model_dump(exclude_none=True)
    reading = repo.apply(vehicle_id, lambda _: fields)
    publish_reading(publisher, reading)
    return reading


@app.get("/telemetry/{vehicle_id}", response_model=Reading, tags=["telemetry"])
def get_reading(
    vehicle_id: str,
    _: Principal = Depends(require_roles(Role.MAINTENANCE, Role.SERVICE)),
    repo: TelemetryRepository = Depends(get_repository),
):
    reading = repo.get(vehicle_id)
    if reading is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Sin telemetría para {vehicle_id}")
    return reading


@app.post("/incidents", response_model=Incident, status_code=201, tags=["incidents"])
def report_incident(
    payload: IncidentCreate,
    principal: Principal = Depends(require_roles(Role.USER, Role.MAINTENANCE)),
    repo: TelemetryRepository = Depends(get_repository),
    incidents: IncidentRepository = Depends(get_incidents),
    publisher=Depends(get_publisher),
):
    if repo.get(payload.vehicle_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Vehículo {payload.vehicle_id} desconocido")
    item = {
        "incident_id": str(uuid.uuid4()),
        "vehicle_id": payload.vehicle_id,
        "kind": payload.kind,
        "description": payload.description,
        "status": OPEN,
        "reported_by": principal.subject,
        "reporter_role": principal.role.value,
        "created_at": now_iso(),
    }
    incidents.create(item)
    logger.info(
        "Incidencia registrada",
        extra={"extra_fields": {"vehicle_id": payload.vehicle_id, "kind": payload.kind}},
    )
    publish(
        publisher,
        "IncidentReported",
        {k: item[k] for k in ("incident_id", "vehicle_id", "kind", "description")}
        | {"reported_by": item["reported_by"], "reporter_role": item["reporter_role"]},
    )
    return item


@app.get("/incidents", response_model=list[Incident], tags=["incidents"])
def list_incidents(
    vehicle_id: str | None = Query(default=None, min_length=1),
    status_filter: Literal["OPEN", "RESOLVED"] | None = Query(default=None, alias="status"),
    _: Principal = Depends(require_roles(Role.MAINTENANCE)),
    incidents: IncidentRepository = Depends(get_incidents),
):
    return incidents.list(vehicle_id, status_filter)
