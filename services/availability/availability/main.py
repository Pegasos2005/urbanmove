"""Microservicio Disponibilidad: único dueño del estado operativo de cada vehículo (ADR-0001).

- Las transiciones que el llamante espera en el momento (`hold`, `start-use`, mantenimiento y
  recolocación) son síncronas y devuelven 200/404/409.
- Las consecuencias (liberar tras cancelar/expirar/finalizar, alertas, bajas) llegan por la cola
  `availability-events`.
- Toda transición es una única escritura condicional (ver `repository.py`), así que dos
  peticiones concurrentes nunca reciben 200 sobre el mismo vehículo y reprocesar un evento es
  idempotente. Cada transición aplicada publica `VehicleStatusChanged`.
"""

import logging
import os
from functools import lru_cache
from typing import Any, Literal

from fastapi import Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from availability import transitions as tr
from availability.repository import AvailabilityRepository, TransitionRejected, now_iso
from urbanmove_common.auth import Principal, Role, require_roles
from urbanmove_common.consumer import EventConsumer
from urbanmove_common.events import EventPublisher, build_event
from urbanmove_common.service import create_app, dynamodb_table

SERVICE = "availability"
logger = logging.getLogger(SERVICE)

# Reintentos de lectura + escritura condicional cuando el ítem cambia entre ambas (eventos).
EVENT_ATTEMPTS = 3

# start-use con reserva: T4 (RESERVED con la misma reserva y usuario) o T5 (AVAILABLE: la reserva
# pudo expirar justo antes). Se aplica con una sola escritura condicional.
START_USE_WITH_RESERVATION = tr.Transition(
    "T4/T5", (tr.AVAILABLE, tr.RESERVED), tr.IN_USE, "start-use con reserva"
)


@lru_cache
def get_repository() -> AvailabilityRepository:
    return AvailabilityRepository(dynamodb_table("AVAILABILITY_TABLE", "urbanmove-availability"))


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


def publish_status_changed(
    publisher,
    before: dict[str, Any] | None,
    after: dict[str, Any],
    reason: str,
    related_id: str | None = None,
) -> None:
    logger.info(
        "Transición aplicada",
        extra={
            "extra_fields": {
                "vehicle_id": after["vehicle_id"],
                "from_status": before["status"] if before else None,
                "to_status": after["status"],
                "reason": reason,
            }
        },
    )
    publish(
        publisher,
        "VehicleStatusChanged",
        {
            "vehicle_id": after["vehicle_id"],
            "type": after["vehicle_type"],
            "from_status": before["status"] if before else None,
            "to_status": after["status"],
            "reason": reason,
            "zone_id": after["zone_id"],
            "related_id": related_id,
        },
    )


def _discard(event: dict[str, Any], why: str, current: dict[str, Any] | None = None) -> None:
    """Transición no válida desde un evento: se descarta y se registra (estados.md)."""
    logger.info(
        "Evento descartado: %s",
        why,
        extra={
            "extra_fields": {
                "event_type": event.get("event_type"),
                "event_id": event.get("event_id"),
                "vehicle_id": event.get("data", {}).get("vehicle_id"),
                "current_status": current["status"] if current else None,
            }
        },
    )


def make_handlers(repo: AvailabilityRepository, publisher) -> dict:
    def on_vehicle_purchased(event: dict[str, Any]) -> None:
        data = event["data"]
        item = {
            "vehicle_id": data["vehicle_id"],
            "vehicle_type": data["type"],
            "zone_id": data["initial_zone_id"],
            "status": tr.AVAILABLE,
            "maintenance_flag": False,
            "reason": "PURCHASE",
            "updated_at": now_iso(),
        }
        if repo.create(item):  # T1
            publish_status_changed(publisher, None, item, "PURCHASE")
        else:
            _discard(event, "el vehículo ya existe")

    def release(
        event: dict[str, Any],
        *,
        busy_status: str,
        id_field: str,
        to_available: tr.Transition,
        to_low_battery: tr.Transition,
        reason: str,
        zone_id: str | None = None,
        remove: tuple[str, ...],
    ) -> None:
        """Libera un vehículo RESERVED/IN_USE solo si la reserva/viaje coincide (T3, T6, T7)."""
        data = event["data"]
        vehicle_id, related_id = data["vehicle_id"], data[id_field]
        for _ in range(EVENT_ATTEMPTS):
            current = repo.get(vehicle_id)
            if (
                current is None
                or current["status"] != busy_status
                or current.get(id_field) != related_id
            ):
                _discard(event, f"no está {busy_status} con ese {id_field}", current)
                return
            flag = bool(current.get("maintenance_flag"))
            transition = to_low_battery if flag else to_available
            fields: dict[str, Any] = {"reason": reason, "related_id": related_id}
            if zone_id:
                fields["zone_id"] = zone_id
            try:
                before, after = repo.apply(
                    vehicle_id,
                    transition,
                    set_fields=fields,
                    remove=remove,
                    condition=f"#{id_field} = :related AND #maintenance_flag = :flag",
                    values={":related": related_id, ":flag": flag},
                )
            except TransitionRejected:
                continue  # cambió entre la lectura y la escritura: se reevalúa
            publish_status_changed(publisher, before, after, reason, related_id)
            return
        raise RuntimeError(f"No se pudo liberar {vehicle_id}: el ítem cambia continuamente")

    def on_reservation_ended(event: dict[str, Any]) -> None:
        reason = (
            "RESERVATION_EXPIRED"
            if event["event_type"] == "ReservationExpired"
            else "RESERVATION_CANCELLED"
        )
        release(
            event,
            busy_status=tr.RESERVED,
            id_field="reservation_id",
            to_available=tr.get("T3", tr.AVAILABLE),
            to_low_battery=tr.get("T3", tr.LOW_BATTERY),
            reason=reason,
            remove=("reservation_id", "reserved_by"),
        )

    def on_ride_finished(event: dict[str, Any]) -> None:
        release(
            event,
            busy_status=tr.IN_USE,
            id_field="ride_id",
            to_available=tr.get("T6"),
            to_low_battery=tr.get("T7"),
            reason="RIDE_FINISHED",
            zone_id=event["data"]["destination_zone_id"],
            remove=("ride_id",),
        )

    def on_alert(event: dict[str, Any]) -> None:
        """T8, o solo `maintenance_flag` si está RESERVED/IN_USE (no se interrumpe al usuario)."""
        vehicle_id = event["data"]["vehicle_id"]
        reason = (
            "BATTERY_LOW" if event["event_type"] == "VehicleBatteryLow" else "MAINTENANCE_REQUIRED"
        )
        for _ in range(EVENT_ATTEMPTS):
            try:
                before, after = repo.apply(
                    vehicle_id,
                    tr.get("T8"),
                    set_fields={"maintenance_flag": True, "reason": reason},
                )
            except TransitionRejected as exc:
                current = exc.current
                if current is None or current["status"] not in (tr.RESERVED, tr.IN_USE):
                    _discard(event, "el vehículo no está disponible ni en uso", current)
                    return
                if repo.set_maintenance_flag(vehicle_id, reason):
                    logger.info(
                        "Alerta pendiente marcada",
                        extra={"extra_fields": {"vehicle_id": vehicle_id, "reason": reason}},
                    )
                    return
                continue  # se liberó entre medias: se reintenta T8
            publish_status_changed(publisher, before, after, reason)
            return
        raise RuntimeError(f"No se pudo aplicar la alerta a {vehicle_id}")

    def on_vehicle_retired(event: dict[str, Any]) -> None:
        vehicle_id = event["data"]["vehicle_id"]
        try:
            before, after = repo.apply(vehicle_id, tr.get("T15"), set_fields={"reason": "RETIRED"})
        except TransitionRejected as exc:
            _discard(event, "no se puede retirar en este estado", exc.current)
            return
        publish_status_changed(publisher, before, after, "RETIRED")

    return {
        "VehiclePurchased": on_vehicle_purchased,
        "ReservationCancelled": on_reservation_ended,
        "ReservationExpired": on_reservation_ended,
        "RideFinished": on_ride_finished,
        "VehicleBatteryLow": on_alert,
        "VehicleMaintenanceRequired": on_alert,
        "VehicleRetired": on_vehicle_retired,
    }


def build_consumer() -> EventConsumer:
    queue = os.environ.get("CONSUMER_QUEUE", "availability-events")
    return EventConsumer(queue, make_handlers(get_repository(), get_publisher()))


app = create_app(
    SERVICE,
    "UrbanMove - Disponibilidad",
    "Estado operativo y zona actual de cada vehículo. Único servicio que lo modifica.",
    readiness_check=lambda: get_repository().ping(),
    consumer_factory=build_consumer,
)


# ---------------------------------------------------------------------------- modelos


class VehicleSnapshot(BaseModel):
    """Respuesta de hold/start-use (contrato de AvailabilityClient)."""

    vehicle_id: str
    vehicle_type: str
    zone_id: str
    status: str


class VehicleStatus(VehicleSnapshot):
    updated_at: str


class Vehicle(VehicleStatus):
    maintenance_flag: bool = False
    reservation_id: str | None = None
    reserved_by: str | None = None
    ride_id: str | None = None
    reason: str | None = None
    related_id: str | None = None


class HoldRequest(BaseModel):
    reservation_id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)


class StartUseRequest(BaseModel):
    ride_id: str = Field(min_length=1)
    user_id: str = Field(min_length=1)
    reservation_id: str | None = None


class TransitionRequest(BaseModel):
    to: Literal[tr.WITHDRAWN, tr.CHARGING, tr.REPAIRING, tr.READY_FOR_SERVICE, tr.AVAILABLE]
    reason: Literal[tr.MAINTENANCE, tr.RELOCATION]
    related_id: str = Field(min_length=1)
    zone_id: str | None = None


class Summary(BaseModel):
    total: int
    by_status: dict[str, int]
    by_zone: dict[str, dict[str, int]]


# ---------------------------------------------------------------------------- API


def _not_found(vehicle_id: str) -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, f"Vehículo {vehicle_id} no encontrado")


def _conflict(current: dict[str, Any], message: str) -> HTTPException:
    return HTTPException(
        status.HTTP_409_CONFLICT,
        {
            "message": message,
            "status": current["status"],
            "zone_id": current["zone_id"],
            "vehicle_type": current["vehicle_type"],
        },
    )


@app.post("/vehicles/{vehicle_id}/hold", response_model=VehicleSnapshot, tags=["internal"])
def hold(
    vehicle_id: str,
    payload: HoldRequest,
    _: Principal = Depends(require_roles(Role.SERVICE)),
    repo: AvailabilityRepository = Depends(get_repository),
    publisher=Depends(get_publisher),
):
    """T2 `AVAILABLE -> RESERVED`. Idempotente por `reservation_id`."""
    try:
        before, after = repo.apply(
            vehicle_id,
            tr.get("T2"),
            set_fields={
                "reservation_id": payload.reservation_id,
                "reserved_by": payload.user_id,
                "reason": "RESERVATION",
                "related_id": payload.reservation_id,
            },
            remove=("ride_id",),
        )
    except TransitionRejected as exc:
        current = exc.current
        if current is None:
            raise _not_found(vehicle_id) from exc
        if (
            current["status"] == tr.RESERVED
            and current.get("reservation_id") == payload.reservation_id
        ):
            return current  # reintento de la misma reserva
        raise _conflict(current, "VEHICLE_NOT_AVAILABLE") from exc
    publish_status_changed(publisher, before, after, "RESERVATION", payload.reservation_id)
    return after


@app.post("/vehicles/{vehicle_id}/start-use", response_model=VehicleSnapshot, tags=["internal"])
def start_use(
    vehicle_id: str,
    payload: StartUseRequest,
    _: Principal = Depends(require_roles(Role.SERVICE)),
    repo: AvailabilityRepository = Depends(get_repository),
    publisher=Depends(get_publisher),
):
    """T4/T5 `-> IN_USE`. Idempotente por `ride_id`."""
    fields = {"ride_id": payload.ride_id, "reason": "RIDE", "related_id": payload.ride_id}
    remove = ("reservation_id", "reserved_by")
    try:
        if payload.reservation_id:
            before, after = repo.apply(
                vehicle_id,
                START_USE_WITH_RESERVATION,
                set_fields=fields,
                remove=remove,
                condition=(
                    "#status = :available OR (#reservation_id = :rid AND #reserved_by = :uid)"
                ),
                values={
                    ":available": tr.AVAILABLE,
                    ":rid": payload.reservation_id,
                    ":uid": payload.user_id,
                },
            )
        else:
            before, after = repo.apply(vehicle_id, tr.get("T5"), set_fields=fields, remove=remove)
    except TransitionRejected as exc:
        current = exc.current
        if current is None:
            raise _not_found(vehicle_id) from exc
        if current["status"] == tr.IN_USE and current.get("ride_id") == payload.ride_id:
            return current  # reintento del mismo viaje
        message = (
            "RESERVATION_MISMATCH"
            if current["status"] == tr.RESERVED and payload.reservation_id
            else "VEHICLE_NOT_AVAILABLE"
        )
        raise _conflict(current, message) from exc
    publish_status_changed(publisher, before, after, "RIDE", payload.ride_id)
    return after


@app.post("/vehicles/{vehicle_id}/transition", response_model=Vehicle, tags=["internal"])
def manual_transition(
    vehicle_id: str,
    payload: TransitionRequest,
    _: Principal = Depends(require_roles(Role.SERVICE)),
    repo: AvailabilityRepository = Depends(get_repository),
    publisher=Depends(get_publisher),
):
    """Transiciones de mantenimiento y recolocación (T9–T14). Idempotente por `related_id`."""
    transition = tr.find_manual(payload.to, payload.reason)
    if transition is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"Transición a {payload.to} no permitida con motivo {payload.reason}",
        )
    if payload.to == tr.AVAILABLE and not payload.zone_id:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "zone_id es obligatorio para volver a servicio"
        )
    fields: dict[str, Any] = {"reason": payload.reason, "related_id": payload.related_id}
    if payload.zone_id:
        fields["zone_id"] = payload.zone_id
    remove: tuple[str, ...] = ()
    if transition.code == "T13":  # reincorporación: se resuelve la alerta pendiente
        fields["maintenance_flag"] = False
        remove = ("flag_reason",)
    try:
        before, after = repo.apply(vehicle_id, transition, set_fields=fields, remove=remove)
    except TransitionRejected as exc:
        current = exc.current
        if current is None:
            raise _not_found(vehicle_id) from exc
        if (
            current["status"] == payload.to
            and current.get("related_id") == payload.related_id
            and current.get("reason") == payload.reason
        ):
            return current  # reintento de la misma operación
        raise _conflict(
            current, f"No se puede pasar de {current['status']} a {payload.to}"
        ) from exc
    publish_status_changed(publisher, before, after, payload.reason, payload.related_id)
    return after


@app.get("/availability", response_model=list[VehicleStatus], tags=["availability"])
def list_available(
    zone_id: str = Query(..., min_length=1),
    vehicle_type: Literal["BIKE", "SCOOTER"] | None = Query(default=None, alias="type"),
    # SERVICE: relocation elige aquí los vehículos a retirar de la zona origen.
    _: Principal = Depends(require_roles(Role.USER, Role.MAINTENANCE, Role.SERVICE)),
    repo: AvailabilityRepository = Depends(get_repository),
):
    return repo.list_available(zone_id, vehicle_type)


@app.get("/availability/summary", response_model=Summary, tags=["availability"])
def summary(
    _: Principal = Depends(require_roles(Role.MAINTENANCE)),
    repo: AvailabilityRepository = Depends(get_repository),
):
    return repo.summary()


@app.get("/vehicles/{vehicle_id}/status", response_model=VehicleStatus, tags=["vehicles"])
def vehicle_status(
    vehicle_id: str,
    _: Principal = Depends(require_roles(Role.USER, Role.MAINTENANCE, Role.SERVICE)),
    repo: AvailabilityRepository = Depends(get_repository),
):
    vehicle = repo.get(vehicle_id)
    if vehicle is None:
        raise _not_found(vehicle_id)
    return vehicle


@app.get("/vehicles", response_model=list[Vehicle], tags=["vehicles"])
def list_vehicles(
    status_filter: str | None = Query(default=None, alias="status"),
    _: Principal = Depends(require_roles(Role.MAINTENANCE, Role.SERVICE)),
    repo: AvailabilityRepository = Depends(get_repository),
):
    if status_filter is not None and status_filter not in tr.STATUSES:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, f"Estado desconocido: {status_filter}"
        )
    return repo.list_by_status(status_filter)
