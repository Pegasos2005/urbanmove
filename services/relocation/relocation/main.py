"""Microservicio Recolocación: órdenes de redistribución de vehículos entre zonas.

- Las órdenes se crean a mano (`MANUAL`) o desde `DemandHotspotDetected` (`AUTO`, cola
  `relocation-events`, lo publica `relocation-planner`).
- **Una orden abierta por zona destino** (`ZoneLock`): un hotspot de una zona que ya tiene orden
  abierta se ignora, lo que además hace idempotente al consumidor.
- El estado de los vehículos es de `availability` (ADR-0001). `start` elige hasta `quantity`
  vehículos `AVAILABLE` del tipo en la zona origen (`GET /availability`) y los retira (T10);
  `complete` los deja `AVAILABLE` en la zona destino (T14); `cancel` de una orden en curso los
  devuelve a la zona origen (también T14). Todas las llamadas usan `related_id = order_id`, así
  que un reintento tras un fallo intermedio es seguro.
- Si availability rechaza un vehículo concreto (409: alguien lo reservó entre medias) se sigue con
  los demás y la orden registra cuántos se movieron realmente (`moved_count`).
"""

import logging
import math
import os
import uuid
from datetime import datetime
from functools import lru_cache
from typing import Any, Literal

from fastapi import Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, model_validator

from relocation.repository import (
    ACTIVE,
    ASSIGNED,
    CANCELLED,
    COMPLETED,
    CREATED,
    IN_PROGRESS,
    InvalidTransition,
    RelocationRepository,
    now_iso,
)
from urbanmove_common.auth import Principal, Role, require_roles
from urbanmove_common.clients import AvailabilityClient, VehicleNotAvailable
from urbanmove_common.consumer import EventConsumer
from urbanmove_common.events import EventPublisher, build_event
from urbanmove_common.http import DependencyUnavailable
from urbanmove_common.locks import ActiveOperationExists
from urbanmove_common.service import create_app, dynamodb_table

SERVICE = "relocation"
logger = logging.getLogger(SERVICE)

# Motivo con el que availability registra las transiciones de recolocación (T10, T14).
REASON = "RELOCATION"
MAX_QUANTITY = 20

VehicleType = Literal["BIKE", "SCOOTER"]


@lru_cache
def get_repository() -> RelocationRepository:
    return RelocationRepository(dynamodb_table("RELOCATION_TABLE", "urbanmove-relocation"))


@lru_cache
def get_publisher() -> EventPublisher:
    return EventPublisher()


@lru_cache
def get_availability() -> AvailabilityClient:
    return AvailabilityClient.from_env(SERVICE)


def minutes_between(start_iso: str | None, end_iso: str) -> int:
    """Minutos transcurridos, redondeados hacia arriba (0 si no hay inicio)."""
    if not start_iso:
        return 0
    seconds = (datetime.fromisoformat(end_iso) - datetime.fromisoformat(start_iso)).total_seconds()
    return max(0, math.ceil(seconds / 60))


# ---------------------------------------------------------------------------- eventos


def publish(publisher, event_type: str, data: dict[str, Any]) -> None:
    """Publica tras persistir. Un fallo se registra con correlation_id (ver ADR-0002)."""
    try:
        publisher.publish(build_event(event_type, SERVICE, data))
    except Exception:
        logger.exception(
            "No se pudo publicar evento", extra={"extra_fields": {"event_type": event_type}}
        )


def publish_status_changed(publisher, before: dict[str, Any], after: dict[str, Any]) -> None:
    publish(
        publisher,
        "RelocationOrderStatusChanged",
        {
            "order_id": after["order_id"],
            "from_status": before["status"],
            "to_status": after["status"],
            "assigned_to": after.get("assigned_to"),
        },
    )


class OrderAlreadyOpen(Exception):
    def __init__(self, order: dict[str, Any] | None, order_id: str) -> None:
        super().__init__(order_id)
        self.order = order
        self.order_id = order_id


def open_order(
    repo: RelocationRepository,
    publisher,
    *,
    source_zone_id: str,
    target_zone_id: str,
    vehicle_type: str,
    quantity: int,
    origin: str,
    created_by: str,
    notes: str | None = None,
    hotspot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Crea una orden CREATED. Lanza `OrderAlreadyOpen` si la zona destino ya tiene una activa."""
    order_id = str(uuid.uuid4())
    try:
        repo.lock.acquire(target_zone_id, order_id)
    except ActiveOperationExists as exc:
        raise OrderAlreadyOpen(repo.get(exc.active_id), exc.active_id) from exc
    now = now_iso()
    item = {
        "order_id": order_id,
        "source_zone_id": source_zone_id,
        "target_zone_id": target_zone_id,
        "vehicle_type": vehicle_type,
        "quantity": quantity,
        "origin": origin,
        "status": CREATED,
        "created_by": created_by,
        "notes": notes,
        "hotspot": hotspot,
        "assigned_to": None,
        "vehicle_ids": [],
        "created_at": now,
        "updated_at": now,
    }
    try:
        repo.create(item)
    except Exception:
        repo.lock.release(target_zone_id, order_id)
        raise
    logger.info(
        "Orden de recolocación creada",
        extra={
            "extra_fields": {
                "order_id": order_id,
                "source_zone_id": source_zone_id,
                "target_zone_id": target_zone_id,
                "quantity": quantity,
                "origin": origin,
            }
        },
    )
    publish(
        publisher,
        "RelocationOrderCreated",
        {
            "order_id": order_id,
            "source_zone_id": source_zone_id,
            "target_zone_id": target_zone_id,
            "vehicle_type": vehicle_type,
            "quantity": quantity,
            "origin": origin,
        },
    )
    return item


def make_handlers(repo: RelocationRepository, publisher) -> dict:
    def on_hotspot(event: dict[str, Any]) -> None:
        """Crea una orden AUTO, salvo que la zona destino ya tenga una abierta (idempotente)."""
        data = event["data"]
        target, source = data["target_zone_id"], data["source_zone_id"]
        fields = {"target_zone_id": target, "source_zone_id": source}
        if target == source:
            logger.warning(
                "Hotspot con origen igual a destino; se descarta", extra={"extra_fields": fields}
            )
            return
        quantity = min(MAX_QUANTITY, max(1, int(data.get("suggested_quantity") or 1)))
        hotspot = {
            key: data.get(key)
            for key in ("available", "demand_last_hour", "window_start", "window_end")
        }
        try:
            open_order(
                repo,
                publisher,
                source_zone_id=source,
                target_zone_id=target,
                vehicle_type=data["vehicle_type"],
                quantity=quantity,
                origin="AUTO",
                created_by="relocation-planner",
                hotspot={**hotspot, "event_id": event.get("event_id")},
            )
        except OrderAlreadyOpen as exc:
            if exc.order is None:
                # Bloqueo recién creado por otra petición cuya orden aún no existe: se reintenta.
                raise RuntimeError(f"Orden {exc.order_id} en creación; reintentar") from exc
            logger.info(
                "La zona destino ya tiene una orden abierta; hotspot ignorado",
                extra={"extra_fields": {**fields, "order_id": exc.order_id}},
            )

    return {"DemandHotspotDetected": on_hotspot}


def build_consumer() -> EventConsumer:
    queue = os.environ.get("CONSUMER_QUEUE", "relocation-events")
    return EventConsumer(queue, make_handlers(get_repository(), get_publisher()))


app = create_app(
    SERVICE,
    "UrbanMove - Recolocación",
    "Órdenes de redistribución de vehículos entre zonas (automáticas o manuales).",
    readiness_check=lambda: get_repository().ping(),
    consumer_factory=build_consumer,
)


# ---------------------------------------------------------------------------- modelos


class Order(BaseModel):
    order_id: str
    source_zone_id: str
    target_zone_id: str
    vehicle_type: str
    quantity: int
    origin: str
    status: str
    created_by: str
    notes: str | None = None
    hotspot: dict[str, Any] | None = None
    assigned_to: str | None = None
    vehicle_ids: list[str] = []
    moved_count: int | None = None
    rejected_vehicle_ids: list[str] = []
    delivered_vehicle_ids: list[str] = []
    returned_vehicle_ids: list[str] = []
    created_at: str
    updated_at: str
    started_at: str | None = None
    completed_at: str | None = None
    cancelled_at: str | None = None
    delay_min: int | None = None


class OrderCreate(BaseModel):
    source_zone_id: str = Field(min_length=1)
    target_zone_id: str = Field(min_length=1)
    vehicle_type: VehicleType
    quantity: int = Field(ge=1, le=MAX_QUANTITY)
    notes: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def different_zones(self) -> "OrderCreate":
        if self.source_zone_id == self.target_zone_id:
            raise ValueError("La zona origen y la zona destino deben ser distintas")
        return self


class AssignRequest(BaseModel):
    assigned_to: str | None = Field(default=None, min_length=1)


# ---------------------------------------------------------------------------- API

Staff = Depends(require_roles(Role.MAINTENANCE))


def _load(repo: RelocationRepository, order_id: str) -> dict[str, Any]:
    order = repo.get(order_id)
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Orden de recolocación no encontrada")
    return order


def _conflict(order: dict[str, Any] | None, action: str) -> HTTPException:
    current = order["status"] if order else "desconocido"
    return HTTPException(
        status.HTTP_409_CONFLICT, f"No se puede {action} una orden en estado {current}"
    )


def _require(order: dict[str, Any], statuses: tuple[str, ...], action: str) -> None:
    if order["status"] not in statuses:
        raise _conflict(order, action)


def _return_vehicles(
    availability: AvailabilityClient, order: dict[str, Any], vehicle_ids: list[str], zone_id: str
) -> tuple[list[str], list[str]]:
    """T14 `WITHDRAWN -> AVAILABLE` en `zone_id`. Devuelve (movidos, rechazados).

    Un 404/409 de un vehículo concreto (p. ej. dado de baja mientras tanto) no detiene al resto.
    `DependencyUnavailable` se propaga (503): el reintento es seguro por `related_id`.
    """
    moved, rejected = [], []
    for vehicle_id in vehicle_ids:
        try:
            availability.transition(vehicle_id, "AVAILABLE", REASON, order["order_id"], zone_id)
            moved.append(vehicle_id)
        except VehicleNotAvailable as exc:
            rejected.append(vehicle_id)
            logger.warning(
                "availability rechazó devolver el vehículo a servicio",
                extra={
                    "extra_fields": {
                        "order_id": order["order_id"],
                        "vehicle_id": vehicle_id,
                        "vehicle_status": exc.status,
                    }
                },
            )
    return moved, rejected


@app.get("/relocation-orders", response_model=list[Order], tags=["relocation"])
def list_orders(
    status_filter: Literal["CREATED", "ASSIGNED", "IN_PROGRESS", "COMPLETED", "CANCELLED"]
    | None = Query(default=None, alias="status"),
    _: Principal = Staff,
    repo: RelocationRepository = Depends(get_repository),
):
    return repo.list(status_filter)


@app.post("/relocation-orders", response_model=Order, status_code=201, tags=["relocation"])
def create_order(
    payload: OrderCreate,
    principal: Principal = Staff,
    repo: RelocationRepository = Depends(get_repository),
    publisher=Depends(get_publisher),
):
    try:
        return open_order(
            repo,
            publisher,
            source_zone_id=payload.source_zone_id,
            target_zone_id=payload.target_zone_id,
            vehicle_type=payload.vehicle_type,
            quantity=payload.quantity,
            origin="MANUAL",
            created_by=principal.subject,
            notes=payload.notes,
        )
    except OrderAlreadyOpen as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {"message": "ORDER_ALREADY_OPEN", "order_id": exc.order_id},
        ) from exc


@app.get("/relocation-orders/{order_id}", response_model=Order, tags=["relocation"])
def get_order(
    order_id: str,
    _: Principal = Staff,
    repo: RelocationRepository = Depends(get_repository),
):
    return _load(repo, order_id)


@app.post("/relocation-orders/{order_id}/assign", response_model=Order, tags=["relocation"])
def assign_order(
    order_id: str,
    payload: AssignRequest | None = None,
    principal: Principal = Staff,
    repo: RelocationRepository = Depends(get_repository),
    publisher=Depends(get_publisher),
):
    """`CREATED -> ASSIGNED` (o reasignación). Sin `assigned_to`, se asigna a quien llama."""
    order = _load(repo, order_id)
    _require(order, (CREATED, ASSIGNED), "asignar")
    assignee = (payload.assigned_to if payload else None) or principal.subject
    try:
        updated = repo.update(
            order_id, (CREATED, ASSIGNED), {"status": ASSIGNED, "assigned_to": assignee}
        )
    except InvalidTransition as exc:
        raise _conflict(repo.get(order_id), "asignar") from exc
    publish_status_changed(publisher, order, updated)
    return updated


@app.post("/relocation-orders/{order_id}/start", response_model=Order, tags=["relocation"])
def start_order(
    order_id: str,
    principal: Principal = Staff,
    repo: RelocationRepository = Depends(get_repository),
    availability: AvailabilityClient = Depends(get_availability),
    publisher=Depends(get_publisher),
):
    """Retira hasta `quantity` vehículos de la zona origen (T10) y pasa a `IN_PROGRESS`.

    Si la orden no estaba asignada, se asigna a quien la inicia.
    """
    order = _load(repo, order_id)
    startable = (CREATED, ASSIGNED)
    _require(order, startable, "iniciar")
    claim = str(uuid.uuid4())
    try:
        repo.claim_start(order_id, claim, startable)
    except InvalidTransition as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "La orden ya se está iniciando en otra petición"
        ) from exc

    moved: list[str] = []
    rejected: list[str] = []
    try:
        candidates = availability.list_available(order["source_zone_id"], order["vehicle_type"])
        for vehicle in candidates:
            if len(moved) >= order["quantity"]:
                break
            try:
                availability.transition(vehicle.vehicle_id, "WITHDRAWN", REASON, order_id)
            except VehicleNotAvailable:
                # Reservado o en uso desde que se listó: se sigue con el siguiente.
                rejected.append(vehicle.vehicle_id)
                continue
            except DependencyUnavailable:
                if not moved:
                    raise
                # Se registra lo ya movido; la orden sigue adelante con menos vehículos.
                logger.warning(
                    "availability dejó de responder; la orden sigue con los ya retirados",
                    extra={"extra_fields": {"order_id": order_id, "moved": len(moved)}},
                )
                break
            moved.append(vehicle.vehicle_id)
    except Exception:
        repo.release_claim(order_id, claim)
        raise

    if not moved:
        repo.release_claim(order_id, claim)
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                "message": "NO_VEHICLES_AVAILABLE",
                "source_zone_id": order["source_zone_id"],
                "vehicle_type": order["vehicle_type"],
            },
        )

    try:
        updated = repo.update(
            order_id,
            startable,
            {
                "status": IN_PROGRESS,
                "assigned_to": order.get("assigned_to") or principal.subject,
                "vehicle_ids": moved,
                "moved_count": len(moved),
                "rejected_vehicle_ids": rejected,
                "started_at": now_iso(),
            },
            remove=("start_claim", "start_claimed_at"),
            condition="start_claim = :claim",
            values={":claim": claim},
        )
    except InvalidTransition as exc:
        # Cancelada mientras se retiraban los vehículos: se devuelven a la zona origen.
        _return_vehicles(availability, order, moved, order["source_zone_id"])
        raise _conflict(repo.get(order_id), "iniciar") from exc

    if len(moved) < order["quantity"]:
        logger.warning(
            "Recolocación iniciada con menos vehículos de los pedidos",
            extra={
                "extra_fields": {
                    "order_id": order_id,
                    "requested": order["quantity"],
                    "moved": len(moved),
                }
            },
        )
    publish_status_changed(publisher, order, updated)
    return updated


@app.post("/relocation-orders/{order_id}/complete", response_model=Order, tags=["relocation"])
def complete_order(
    order_id: str,
    _: Principal = Staff,
    repo: RelocationRepository = Depends(get_repository),
    availability: AvailabilityClient = Depends(get_availability),
    publisher=Depends(get_publisher),
):
    """Deja los vehículos `AVAILABLE` en la zona destino (T14) y completa la orden."""
    order = _load(repo, order_id)
    _require(order, (IN_PROGRESS,), "completar")
    delivered, rejected = _return_vehicles(
        availability, order, order["vehicle_ids"], order["target_zone_id"]
    )
    completed_at = now_iso()
    delay = minutes_between(order["created_at"], completed_at)
    try:
        updated = repo.close(
            order,
            (IN_PROGRESS,),
            {
                "status": COMPLETED,
                "completed_at": completed_at,
                "delay_min": delay,
                "delivered_vehicle_ids": delivered,
                "rejected_vehicle_ids": [*order.get("rejected_vehicle_ids", []), *rejected],
            },
        )
    except InvalidTransition as exc:
        raise _conflict(repo.get(order_id), "completar") from exc
    publish_status_changed(publisher, order, updated)
    publish(
        publisher,
        "RelocationOrderCompleted",
        {
            "order_id": order_id,
            "vehicle_ids": delivered,
            "source_zone_id": order["source_zone_id"],
            "target_zone_id": order["target_zone_id"],
            "delay_min": delay,
        },
    )
    return updated


@app.post("/relocation-orders/{order_id}/cancel", response_model=Order, tags=["relocation"])
def cancel_order(
    order_id: str,
    _: Principal = Staff,
    repo: RelocationRepository = Depends(get_repository),
    availability: AvailabilityClient = Depends(get_availability),
    publisher=Depends(get_publisher),
):
    """Cancela la orden. Si estaba `IN_PROGRESS`, devuelve los vehículos a la zona origen."""
    order = _load(repo, order_id)
    _require(order, ACTIVE, "cancelar")
    fields: dict[str, Any] = {"status": CANCELLED, "cancelled_at": now_iso()}
    if order["status"] == IN_PROGRESS:
        returned, _rejected = _return_vehicles(
            availability, order, order["vehicle_ids"], order["source_zone_id"]
        )
        fields["returned_vehicle_ids"] = returned
    try:
        updated = repo.close(order, (order["status"],), fields)
    except InvalidTransition as exc:
        raise _conflict(repo.get(order_id), "cancelar") from exc
    publish_status_changed(publisher, order, updated)
    return updated
