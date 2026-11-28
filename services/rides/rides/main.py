"""Microservicio Viajes: inicio y fin de uso, duración, zonas y coste preliminar.

Degradación funcional: si `zones` no responde al finalizar, el viaje termina igualmente
con `zone_validated=false` (el usuario no se queda bloqueado por un servicio secundario).
"""

import logging
import time
import uuid
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from fastapi import Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from rides.pricing import billable_minutes, estimated_distance_km, ride_cost
from rides.repository import IN_PROGRESS, STARTING, InvalidTransition, RideRepository
from urbanmove_common.auth import Principal, Role, ensure_self_or_admin, require_roles
from urbanmove_common.clients import AvailabilityClient, VehicleNotAvailable, ZonesClient
from urbanmove_common.events import EventPublisher, build_event
from urbanmove_common.locks import ActiveOperationExists
from urbanmove_common.service import create_app, dynamodb_table

SERVICE = "rides"
logger = logging.getLogger(SERVICE)


@lru_cache
def get_repository() -> RideRepository:
    return RideRepository(dynamodb_table("RIDES_TABLE", "urbanmove-rides"))


@lru_cache
def get_publisher() -> EventPublisher:
    return EventPublisher()


@lru_cache
def get_availability() -> AvailabilityClient:
    return AvailabilityClient.from_env(SERVICE)


@lru_cache
def get_zones() -> ZonesClient:
    return ZonesClient.from_env(SERVICE)


app = create_app(
    SERVICE,
    "UrbanMove - Viajes",
    "Inicio y fin de uso de un vehículo. Calcula duración, zonas y coste preliminar.",
    readiness_check=lambda: get_repository().ping(),
)


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat()


def publish(publisher, event_type: str, data: dict[str, Any]) -> None:
    try:
        publisher.publish(build_event(event_type, SERVICE, data))
    except Exception:
        logger.exception(
            "No se pudo publicar evento", extra={"extra_fields": {"event_type": event_type}}
        )


class RideStart(BaseModel):
    vehicle_id: str
    reservation_id: str | None = None


class RideFinish(BaseModel):
    destination_zone_id: str
    distance_km: float | None = Field(default=None, ge=0, le=200)


class Ride(BaseModel):
    ride_id: str
    user_id: str
    vehicle_id: str
    vehicle_type: str | None = None
    reservation_id: str | None = None
    status: str
    origin_zone_id: str | None = None
    destination_zone_id: str | None = None
    started_at: str
    finished_at: str | None = None
    duration_min: int | None = None
    distance_km: float | None = None
    cost_eur: float | None = None
    zone_validated: bool | None = None


def _load_owned(repo: RideRepository, ride_id: str, principal: Principal) -> dict[str, Any]:
    """Carga el viaje; los usuarios solo ven los suyos, mantenimiento puede leer todos."""
    ride = repo.get(ride_id)
    if ride is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Viaje no encontrado")
    if principal.role != Role.MAINTENANCE:
        ensure_self_or_admin(principal, ride["user_id"])
    return ride


@app.post("/rides", response_model=Ride, status_code=201, tags=["rides"])
def start_ride(
    payload: RideStart,
    principal: Principal = Depends(require_roles(Role.USER)),
    repo: RideRepository = Depends(get_repository),
    availability: AvailabilityClient = Depends(get_availability),
    publisher=Depends(get_publisher),
):
    user_id = principal.subject
    ride_id = str(uuid.uuid4())
    now = time.time()

    try:
        repo.lock.acquire(user_id, ride_id)
    except ActiveOperationExists as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"Ya tienes un viaje en curso ({exc.active_id})"
        ) from exc

    # El viaje se registra como STARTING antes de llamar a availability para que nunca
    # exista un vehículo IN_USE sin viaje asociado.
    repo.create(
        {
            "ride_id": ride_id,
            "user_id": user_id,
            "vehicle_id": payload.vehicle_id,
            "reservation_id": payload.reservation_id,
            "status": STARTING,
            "started_at": iso(now),
            "started_at_epoch": int(now),
        }
    )
    try:
        vehicle = availability.start_use(
            payload.vehicle_id, ride_id, user_id, payload.reservation_id
        )
    except VehicleNotAvailable as exc:
        repo.delete(ride_id)
        repo.lock.release(user_id, ride_id)
        code = status.HTTP_404_NOT_FOUND if exc.reason == "NOT_FOUND" else status.HTTP_409_CONFLICT
        raise HTTPException(
            code, f"No se puede usar el vehículo ({exc.status or exc.reason})"
        ) from exc
    except Exception:
        repo.delete(ride_id)
        repo.lock.release(user_id, ride_id)
        raise

    ride = repo.update(
        ride_id,
        STARTING,
        {
            "status": IN_PROGRESS,
            "vehicle_type": vehicle.vehicle_type,
            "origin_zone_id": vehicle.zone_id,
        },
    )
    publish(
        publisher,
        "RideStarted",
        {
            "ride_id": ride_id,
            "user_id": user_id,
            "vehicle_id": vehicle.vehicle_id,
            "vehicle_type": vehicle.vehicle_type,
            "reservation_id": payload.reservation_id,
            "origin_zone_id": vehicle.zone_id,
            "started_at": ride["started_at"],
        },
    )
    return ride


def _validate_zone(zones: ZonesClient, zone_id: str) -> bool:
    """True si se validó, False si zones no está disponible (degradación). 422 si no es válida."""
    try:
        zone = zones.get_zone(zone_id)
    except Exception:
        logger.warning(
            "zones no disponible: se finaliza el viaje sin validar la zona (degradación funcional)",
            extra={"extra_fields": {"zone_id": zone_id}},
        )
        return False
    if zone is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"La zona {zone_id} no existe")
    if not zone.get("active", True) or not zone.get("parking_allowed", True):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, f"No se permite aparcar en la zona {zone_id}"
        )
    return True


@app.post("/rides/{ride_id}/finish", response_model=Ride, tags=["rides"])
def finish_ride(
    ride_id: str,
    payload: RideFinish,
    principal: Principal = Depends(require_roles(Role.USER)),
    repo: RideRepository = Depends(get_repository),
    zones: ZonesClient = Depends(get_zones),
    publisher=Depends(get_publisher),
):
    ride = _load_owned(repo, ride_id, principal)
    if ride["status"] != IN_PROGRESS:
        raise HTTPException(status.HTTP_409_CONFLICT, f"El viaje está {ride['status']}")

    zone_validated = _validate_zone(zones, payload.destination_zone_id)
    now = time.time()
    minutes = billable_minutes(ride["started_at_epoch"], now)
    vehicle_type = ride["vehicle_type"]
    distance = (
        payload.distance_km
        if payload.distance_km is not None
        else estimated_distance_km(vehicle_type, minutes)
    )
    changes = {
        "destination_zone_id": payload.destination_zone_id,
        "finished_at": iso(now),
        "duration_min": minutes,
        "distance_km": distance,
        "cost_eur": ride_cost(vehicle_type, minutes),
        "zone_validated": zone_validated,
    }
    try:
        repo.finish(ride, changes)
    except InvalidTransition as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "El viaje ya estaba finalizado") from exc

    finished = repo.get(ride_id)
    publish(
        publisher,
        "RideFinished",
        {
            key: finished.get(key)
            for key in (
                "ride_id",
                "user_id",
                "vehicle_id",
                "vehicle_type",
                "origin_zone_id",
                "destination_zone_id",
                "started_at",
                "finished_at",
                "duration_min",
                "distance_km",
                "cost_eur",
                "zone_validated",
            )
        },
    )
    return finished


@app.get("/rides", response_model=list[Ride], tags=["rides"])
def list_rides(
    user_id: str = Query(...),
    status_filter: str | None = Query(default=None, alias="status"),
    principal: Principal = Depends(require_roles(Role.USER, Role.MAINTENANCE)),
    repo: RideRepository = Depends(get_repository),
):
    if principal.role == Role.USER:
        ensure_self_or_admin(principal, user_id)
    return repo.list_by_user(user_id, status_filter)


@app.get("/rides/{ride_id}", response_model=Ride, tags=["rides"])
def get_ride(
    ride_id: str,
    principal: Principal = Depends(require_roles(Role.USER, Role.MAINTENANCE)),
    repo: RideRepository = Depends(get_repository),
):
    return _load_owned(repo, ride_id, principal)
