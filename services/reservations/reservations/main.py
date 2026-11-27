"""Microservicio Reservas.

Garantías:
- Un vehículo no se reserva dos veces: lo garantiza `availability` con escritura condicional
  (ADR-0001); aquí solo se llama a `hold` y se respeta su 409.
- Un usuario tiene como máximo una reserva activa (bloqueo por usuario en la tabla propia).
- Expiración: la Lambda `reservation-expiry` llama a `/expire` 10 min después de
  VehicleReserved/ReservationConfirmed; la operación es idempotente.
"""

import logging
import os
import time
import uuid
from functools import lru_cache
from typing import Any

from fastapi import Depends, HTTPException, Query, status
from pydantic import BaseModel

from reservations.repository import (
    ACTIVE,
    CANCELLED,
    CONSUMED,
    EXPIRED,
    PENDING,
    InvalidTransition,
    ReservationRepository,
    iso,
)
from urbanmove_common.auth import Principal, Role, ensure_self_or_admin, require_roles
from urbanmove_common.clients import AvailabilityClient, VehicleNotAvailable
from urbanmove_common.consumer import EventConsumer
from urbanmove_common.events import EventPublisher, build_event
from urbanmove_common.locks import ActiveOperationExists
from urbanmove_common.service import create_app, dynamodb_table

SERVICE = "reservations"
logger = logging.getLogger(SERVICE)


def ttl_seconds() -> int:
    return int(os.environ.get("RESERVATION_TTL_SECONDS", "600"))


@lru_cache
def get_repository() -> ReservationRepository:
    return ReservationRepository(dynamodb_table("RESERVATIONS_TABLE", "urbanmove-reservations"))


@lru_cache
def get_publisher() -> EventPublisher:
    return EventPublisher()


@lru_cache
def get_availability() -> AvailabilityClient:
    return AvailabilityClient.from_env(SERVICE)


# ---------------------------------------------------------------------------- eventos


def publish(publisher, event_type: str, data: dict[str, Any]) -> None:
    """Publica tras persistir. Un fallo se registra con correlation_id (ver ADR-0002)."""
    try:
        publisher.publish(build_event(event_type, SERVICE, data))
    except Exception:
        logger.exception(
            "No se pudo publicar evento", extra={"extra_fields": {"event_type": event_type}}
        )


def _event_data(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "reservation_id": r["reservation_id"],
        "user_id": r["user_id"],
        "vehicle_id": r["vehicle_id"],
        "vehicle_type": r["vehicle_type"],
        "zone_id": r["zone_id"],
    }


def make_handlers(repo: ReservationRepository) -> dict:
    def on_ride_started(event: dict[str, Any]) -> None:
        reservation_id = event["data"].get("reservation_id")
        if not reservation_id:
            return
        reservation = repo.get(reservation_id)
        if reservation is None:
            logger.warning("RideStarted con reserva desconocida")
            return
        try:
            # EXPIRED incluido: si la expiración se cruzó con el inicio del viaje, gana el viaje.
            repo.finish(reservation, CONSUMED, (*ACTIVE, EXPIRED))
        except InvalidTransition:
            logger.info("Reserva ya consumida o cancelada; evento ignorado")

    return {"RideStarted": on_ride_started}


def build_consumer() -> EventConsumer:
    queue = os.environ.get("CONSUMER_QUEUE", "reservations-events")
    return EventConsumer(queue, make_handlers(get_repository()))


app = create_app(
    SERVICE,
    "UrbanMove - Reservas",
    "Crea, confirma, cancela y expira reservas. Evita dobles reservas vía availability.",
    readiness_check=lambda: get_repository().ping(),
    consumer_factory=build_consumer,
)


# ---------------------------------------------------------------------------- API


class ReservationCreate(BaseModel):
    vehicle_id: str


class Reservation(BaseModel):
    reservation_id: str
    user_id: str
    vehicle_id: str
    vehicle_type: str
    zone_id: str
    status: str
    created_at: str
    updated_at: str
    expires_at: str
    confirmed_at: str | None = None
    ended_at: str | None = None


class ExpireResult(BaseModel):
    reservation_id: str
    expired: bool
    status: str


def _load_owned(repo: ReservationRepository, reservation_id: str, principal: Principal) -> dict:
    """Carga la reserva; los usuarios solo ven las suyas, mantenimiento puede leer todas."""
    reservation = repo.get(reservation_id)
    if reservation is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Reserva no encontrada")
    if principal.role != Role.MAINTENANCE:
        ensure_self_or_admin(principal, reservation["user_id"])
    return reservation


@app.post("/reservations", response_model=Reservation, status_code=201, tags=["reservations"])
def create_reservation(
    payload: ReservationCreate,
    principal: Principal = Depends(require_roles(Role.USER)),
    repo: ReservationRepository = Depends(get_repository),
    availability: AvailabilityClient = Depends(get_availability),
    publisher=Depends(get_publisher),
):
    user_id = principal.subject
    reservation_id = str(uuid.uuid4())

    # 1. Una reserva activa por usuario.
    try:
        repo.lock.acquire(user_id, reservation_id)
    except ActiveOperationExists as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"Ya tienes una reserva activa ({exc.active_id})"
        ) from exc

    # 2. Bloqueo atómico del vehículo en availability.
    try:
        vehicle = availability.hold(payload.vehicle_id, reservation_id, user_id)
    except VehicleNotAvailable as exc:
        repo.lock.release(user_id, reservation_id)
        publish(
            publisher,
            "ReservationRejected",
            {
                "user_id": user_id,
                "vehicle_id": payload.vehicle_id,
                "zone_id": exc.zone_id,
                "vehicle_type": exc.vehicle_type,
                "reason": exc.reason,
            },
        )
        code = status.HTTP_404_NOT_FOUND if exc.reason == "NOT_FOUND" else status.HTTP_409_CONFLICT
        raise HTTPException(code, f"Vehículo no disponible ({exc.status or exc.reason})") from exc
    except Exception:
        repo.lock.release(user_id, reservation_id)
        raise  # DependencyUnavailable -> 503

    # 3. Persistir la reserva. Si falla, se compensa liberando el vehículo.
    now = time.time()
    expires = now + ttl_seconds()
    item = {
        "reservation_id": reservation_id,
        "user_id": user_id,
        "vehicle_id": vehicle.vehicle_id,
        "vehicle_type": vehicle.vehicle_type,
        "zone_id": vehicle.zone_id,
        "status": PENDING,
        "created_at": iso(now),
        "updated_at": iso(now),
        "expires_at": iso(expires),
        "expires_at_epoch": int(expires),
    }
    try:
        repo.create(item)
    except Exception:
        logger.exception("Fallo al guardar la reserva; se compensa liberando el vehículo")
        publish(publisher, "ReservationCancelled", {**_event_data(item), "reason": "COMPENSATION"})
        repo.lock.release(user_id, reservation_id)
        raise

    publish(publisher, "VehicleReserved", {**_event_data(item), "expires_at": item["expires_at"]})
    return item


@app.get("/reservations", response_model=list[Reservation], tags=["reservations"])
def list_reservations(
    user_id: str = Query(...),
    status_filter: str | None = Query(default=None, alias="status"),
    principal: Principal = Depends(require_roles(Role.USER, Role.MAINTENANCE)),
    repo: ReservationRepository = Depends(get_repository),
):
    if principal.role == Role.USER:
        ensure_self_or_admin(principal, user_id)
    return repo.list_by_user(user_id, status_filter)


@app.get("/reservations/{reservation_id}", response_model=Reservation, tags=["reservations"])
def get_reservation(
    reservation_id: str,
    principal: Principal = Depends(require_roles(Role.USER, Role.MAINTENANCE)),
    repo: ReservationRepository = Depends(get_repository),
):
    return _load_owned(repo, reservation_id, principal)


@app.post(
    "/reservations/{reservation_id}/confirm", response_model=Reservation, tags=["reservations"]
)
def confirm_reservation(
    reservation_id: str,
    principal: Principal = Depends(require_roles(Role.USER)),
    repo: ReservationRepository = Depends(get_repository),
    publisher=Depends(get_publisher),
):
    current = _load_owned(repo, reservation_id, principal)
    try:
        updated = repo.confirm(reservation_id, ttl_seconds())
    except InvalidTransition as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"No se puede confirmar una reserva en estado {current['status']} o ya caducada",
        ) from exc
    publish(
        publisher,
        "ReservationConfirmed",
        {**_event_data(updated), "expires_at": updated["expires_at"]},
    )
    return updated


@app.post(
    "/reservations/{reservation_id}/cancel", response_model=Reservation, tags=["reservations"]
)
def cancel_reservation(
    reservation_id: str,
    principal: Principal = Depends(require_roles(Role.USER)),
    repo: ReservationRepository = Depends(get_repository),
    publisher=Depends(get_publisher),
):
    current = _load_owned(repo, reservation_id, principal)
    try:
        repo.finish(current, CANCELLED, ACTIVE)
    except InvalidTransition as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"No se puede cancelar una reserva {current['status']}"
        ) from exc
    publish(publisher, "ReservationCancelled", {**_event_data(current), "reason": "USER"})
    return repo.get(reservation_id)


@app.post("/reservations/{reservation_id}/expire", response_model=ExpireResult, tags=["internal"])
def expire_reservation(
    reservation_id: str,
    _: Principal = Depends(require_roles(Role.SERVICE)),
    repo: ReservationRepository = Depends(get_repository),
    publisher=Depends(get_publisher),
):
    """Uso interno (Lambda reservation-expiry). Idempotente: si no ha caducado o ya terminó, no hace nada."""
    current = repo.get(reservation_id)
    if current is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Reserva no encontrada")
    try:
        repo.finish(current, EXPIRED, ACTIVE, only_if_expired=True)
    except InvalidTransition:
        latest = repo.get(reservation_id)
        return ExpireResult(reservation_id=reservation_id, expired=False, status=latest["status"])
    publish(publisher, "ReservationExpired", _event_data(current))
    return ExpireResult(reservation_id=reservation_id, expired=True, status=EXPIRED)
