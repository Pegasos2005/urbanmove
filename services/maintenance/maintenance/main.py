"""Microservicio Mantenimiento: órdenes de mantenimiento, tareas y reincorporación.

- Las órdenes se crean a mano o desde las alertas de `maintenance-detector`
  (`VehicleBatteryLow`, `VehicleMaintenanceRequired`, cola `maintenance-events`).
- **Una orden abierta por vehículo** (`VehicleLock`): si llega otra alerta del mismo vehículo,
  su motivo se añade a la orden existente.
- El estado del vehículo es de `availability` (ADR-0001): cada paso que lo cambia llama a
  `POST /vehicles/{id}/transition` (T9, T11, T12, T13) con `related_id = order_id` y la orden
  solo avanza si responde 200. Un 409 de availability se devuelve como 409 al cliente. Como la
  llamada es idempotente por `related_id`, un reintento tras un fallo intermedio es seguro.
"""

import logging
import math
import os
import uuid
from datetime import datetime
from functools import lru_cache
from typing import Any, Literal

from fastapi import Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from maintenance.repository import (
    ASSIGNED,
    CANCELLED,
    COMPLETED,
    IN_PROGRESS,
    OPEN,
    InvalidTransition,
    MaintenanceRepository,
    now_iso,
)
from urbanmove_common.auth import Principal, Role, require_roles
from urbanmove_common.clients import AvailabilityClient, VehicleNotAvailable, VehicleSnapshot
from urbanmove_common.consumer import EventConsumer
from urbanmove_common.events import EventPublisher, build_event
from urbanmove_common.locks import ActiveOperationExists
from urbanmove_common.service import create_app, dynamodb_table

SERVICE = "maintenance"
logger = logging.getLogger(SERVICE)

# Motivo con el que availability registra las transiciones de mantenimiento (T9–T13).
REASON = "MAINTENANCE"
# Estado del vehículo durante cada tipo de tarea (T11).
TASK_TARGET = {"CHARGE": "CHARGING", "REPAIR": "REPAIRING", "INSPECTION": "REPAIRING"}

OrderReason = Literal["BATTERY_LOW", "USAGE", "INCIDENT", "MANUAL"]


@lru_cache
def get_repository() -> MaintenanceRepository:
    return MaintenanceRepository(dynamodb_table("MAINTENANCE_TABLE", "urbanmove-maintenance"))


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


class OrderAlreadyOpen(Exception):
    def __init__(self, order: dict[str, Any] | None, order_id: str) -> None:
        super().__init__(order_id)
        self.order = order
        self.order_id = order_id


def open_order(
    repo: MaintenanceRepository,
    publisher,
    vehicle_id: str,
    reasons: list[str],
    *,
    origin: str,
    created_by: str,
    notes: str | None = None,
) -> dict[str, Any]:
    """Crea una orden OPEN. Lanza `OrderAlreadyOpen` si el vehículo ya tiene una activa."""
    order_id = str(uuid.uuid4())
    try:
        repo.lock.acquire(vehicle_id, order_id)
    except ActiveOperationExists as exc:
        raise OrderAlreadyOpen(repo.get(exc.active_id), exc.active_id) from exc
    now = now_iso()
    item = {
        "order_id": order_id,
        "vehicle_id": vehicle_id,
        "status": OPEN,
        "reasons": list(dict.fromkeys(reasons)),
        "origin": origin,
        "created_by": created_by,
        "notes": notes,
        "assigned_to": None,
        "tasks": [],
        "created_at": now,
        "updated_at": now,
    }
    try:
        repo.create(item)
    except Exception:
        repo.lock.release(vehicle_id, order_id)
        raise
    logger.info(
        "Orden de mantenimiento creada",
        extra={"extra_fields": {"order_id": order_id, "vehicle_id": vehicle_id, "origin": origin}},
    )
    publish(
        publisher,
        "MaintenanceOrderCreated",
        {"order_id": order_id, "vehicle_id": vehicle_id, "reasons": item["reasons"]},
    )
    return item


def make_handlers(repo: MaintenanceRepository, publisher) -> dict:
    def on_alert(event: dict[str, Any]) -> None:
        """Crea una orden OPEN o añade el motivo a la orden abierta del vehículo (idempotente)."""
        data = event["data"]
        vehicle_id = data["vehicle_id"]
        if event["event_type"] == "VehicleBatteryLow":
            reason = "BATTERY_LOW"
        else:
            reason = data.get("reason") if data.get("reason") in ("USAGE", "INCIDENT") else "USAGE"
        try:
            open_order(repo, publisher, vehicle_id, [reason], origin="AUTO", created_by="detector")
        except OrderAlreadyOpen as exc:
            if exc.order is None:
                # Bloqueo recién creado por otra petición cuya orden aún no existe: se reintenta.
                raise RuntimeError(f"Orden {exc.order_id} en creación; reintentar") from exc
            added = repo.add_reason(exc.order_id, reason)
            logger.info(
                "Alerta añadida a la orden abierta" if added else "Motivo ya registrado",
                extra={"extra_fields": {"order_id": exc.order_id, "reason": reason}},
            )

    return {"VehicleBatteryLow": on_alert, "VehicleMaintenanceRequired": on_alert}


def build_consumer() -> EventConsumer:
    queue = os.environ.get("CONSUMER_QUEUE", "maintenance-events")
    return EventConsumer(queue, make_handlers(get_repository(), get_publisher()))


app = create_app(
    SERVICE,
    "UrbanMove - Mantenimiento",
    "Órdenes de mantenimiento: retirada, tareas (recarga, reparación, revisión) y reincorporación.",
    readiness_check=lambda: get_repository().ping(),
    consumer_factory=build_consumer,
)


# ---------------------------------------------------------------------------- modelos


class Task(BaseModel):
    task_id: str
    type: str
    started_at: str
    completed_at: str | None = None
    duration_min: int | None = None


class Order(BaseModel):
    order_id: str
    vehicle_id: str
    status: str
    reasons: list[str]
    origin: str
    created_by: str
    notes: str | None = None
    assigned_to: str | None = None
    tasks: list[Task] = []
    active_task_id: str | None = None
    zone_id: str | None = None
    return_zone_id: str | None = None
    created_at: str
    updated_at: str
    withdrawn_at: str | None = None
    returned_at: str | None = None
    out_of_service_min: int | None = None
    cancelled_at: str | None = None


class OrderCreate(BaseModel):
    vehicle_id: str = Field(min_length=1)
    reasons: list[OrderReason] = Field(default_factory=lambda: ["MANUAL"], min_length=1)
    notes: str | None = Field(default=None, max_length=500)


class AssignRequest(BaseModel):
    assigned_to: str | None = Field(default=None, min_length=1)


class TaskCreate(BaseModel):
    type: Literal["CHARGE", "REPAIR", "INSPECTION"]


class ReturnRequest(BaseModel):
    zone_id: str = Field(min_length=1)


# ---------------------------------------------------------------------------- API

Staff = Depends(require_roles(Role.MAINTENANCE))


def _load(repo: MaintenanceRepository, order_id: str) -> dict[str, Any]:
    order = repo.get(order_id)
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Orden de mantenimiento no encontrada")
    return order


def _conflict(order: dict[str, Any], action: str) -> HTTPException:
    return HTTPException(
        status.HTTP_409_CONFLICT, f"No se puede {action} una orden en estado {order['status']}"
    )


def _require(order: dict[str, Any], statuses: tuple[str, ...], action: str) -> None:
    if order["status"] not in statuses:
        raise _conflict(order, action)


def _move_vehicle(
    availability: AvailabilityClient,
    order: dict[str, Any],
    to: str,
    zone_id: str | None = None,
) -> VehicleSnapshot:
    """Pide la transición a availability; 404/409 se trasladan al cliente."""
    try:
        return availability.transition(
            order["vehicle_id"], to, REASON, order["order_id"], zone_id=zone_id
        )
    except VehicleNotAvailable as exc:
        if exc.reason == "NOT_FOUND":
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, f"Vehículo {order['vehicle_id']} no encontrado"
            ) from exc
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                "message": "VEHICLE_TRANSITION_REJECTED",
                "vehicle_status": exc.status,
                "requested": to,
            },
        ) from exc


@app.get("/maintenance-orders", response_model=list[Order], tags=["maintenance"])
def list_orders(
    status_filter: Literal["OPEN", "ASSIGNED", "IN_PROGRESS", "COMPLETED", "CANCELLED"]
    | None = Query(default=None, alias="status"),
    vehicle_id: str | None = Query(default=None, min_length=1),
    _: Principal = Staff,
    repo: MaintenanceRepository = Depends(get_repository),
):
    return repo.list(status_filter, vehicle_id)


@app.post("/maintenance-orders", response_model=Order, status_code=201, tags=["maintenance"])
def create_order(
    payload: OrderCreate,
    principal: Principal = Staff,
    repo: MaintenanceRepository = Depends(get_repository),
    publisher=Depends(get_publisher),
):
    try:
        return open_order(
            repo,
            publisher,
            payload.vehicle_id,
            list(payload.reasons),
            origin="MANUAL",
            created_by=principal.subject,
            notes=payload.notes,
        )
    except OrderAlreadyOpen as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {"message": "ORDER_ALREADY_OPEN", "order_id": exc.order_id},
        ) from exc


@app.get("/maintenance-orders/{order_id}", response_model=Order, tags=["maintenance"])
def get_order(
    order_id: str,
    _: Principal = Staff,
    repo: MaintenanceRepository = Depends(get_repository),
):
    return _load(repo, order_id)


@app.post("/maintenance-orders/{order_id}/assign", response_model=Order, tags=["maintenance"])
def assign_order(
    order_id: str,
    payload: AssignRequest | None = None,
    principal: Principal = Staff,
    repo: MaintenanceRepository = Depends(get_repository),
):
    """`OPEN -> ASSIGNED` (o reasignación). Sin `assigned_to`, se asigna a quien llama."""
    order = _load(repo, order_id)
    _require(order, (OPEN, ASSIGNED), "asignar")
    assignee = (payload.assigned_to if payload else None) or principal.subject
    try:
        return repo.update(
            order_id, (OPEN, ASSIGNED), set_fields={"status": ASSIGNED, "assigned_to": assignee}
        )
    except InvalidTransition as exc:
        raise _conflict(repo.get(order_id), "asignar") from exc


@app.post("/maintenance-orders/{order_id}/withdraw", response_model=Order, tags=["maintenance"])
def withdraw_vehicle(
    order_id: str,
    _: Principal = Staff,
    repo: MaintenanceRepository = Depends(get_repository),
    availability: AvailabilityClient = Depends(get_availability),
    publisher=Depends(get_publisher),
):
    """Retira el vehículo (T9 `-> WITHDRAWN`) y la orden pasa a `IN_PROGRESS`."""
    order = _load(repo, order_id)
    _require(order, (OPEN, ASSIGNED), "retirar el vehículo de")
    vehicle = _move_vehicle(availability, order, "WITHDRAWN")
    try:
        updated = repo.update(
            order_id,
            (OPEN, ASSIGNED),
            set_fields={
                "status": IN_PROGRESS,
                "withdrawn_at": now_iso(),
                "zone_id": vehicle.zone_id,
            },
        )
    except InvalidTransition as exc:
        raise _conflict(repo.get(order_id), "retirar el vehículo de") from exc
    publish(
        publisher,
        "VehicleWithdrawnForMaintenance",
        {"order_id": order_id, "vehicle_id": order["vehicle_id"], "zone_id": vehicle.zone_id},
    )
    return updated


@app.post(
    "/maintenance-orders/{order_id}/tasks",
    response_model=Order,
    status_code=201,
    tags=["maintenance"],
)
def start_task(
    order_id: str,
    payload: TaskCreate,
    _: Principal = Staff,
    repo: MaintenanceRepository = Depends(get_repository),
    availability: AvailabilityClient = Depends(get_availability),
    publisher=Depends(get_publisher),
):
    """Inicia una tarea (T11 `-> CHARGING/REPAIRING`). Solo una tarea en curso a la vez."""
    order = _load(repo, order_id)
    _require(order, (IN_PROGRESS,), "iniciar tareas en")
    if order.get("active_task_id"):
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"Ya hay una tarea en curso ({order['active_task_id']})"
        )
    _move_vehicle(availability, order, TASK_TARGET[payload.type])
    task = {"task_id": str(uuid.uuid4()), "type": payload.type, "started_at": now_iso()}
    try:
        updated = repo.update(
            order_id,
            (IN_PROGRESS,),
            set_fields={"active_task_id": task["task_id"]},
            set_expressions=("tasks = list_append(tasks, :task)",),
            values={":task": [task]},
            condition="attribute_not_exists(active_task_id)",
        )
    except InvalidTransition as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "La orden cambió mientras se iniciaba la tarea"
        ) from exc
    publish(
        publisher,
        "MaintenanceTaskStarted",
        {
            "order_id": order_id,
            "vehicle_id": order["vehicle_id"],
            "task_id": task["task_id"],
            "task_type": payload.type,
        },
    )
    return updated


@app.post(
    "/maintenance-orders/{order_id}/tasks/{task_id}/complete",
    response_model=Order,
    tags=["maintenance"],
)
def complete_task(
    order_id: str,
    task_id: str,
    _: Principal = Staff,
    repo: MaintenanceRepository = Depends(get_repository),
    availability: AvailabilityClient = Depends(get_availability),
    publisher=Depends(get_publisher),
):
    """Completa la tarea en curso (T12 `-> READY_FOR_SERVICE`)."""
    order = _load(repo, order_id)
    index = next((i for i, t in enumerate(order["tasks"]) if t["task_id"] == task_id), None)
    if index is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tarea no encontrada")
    if order["status"] != IN_PROGRESS or order.get("active_task_id") != task_id:
        raise HTTPException(status.HTTP_409_CONFLICT, "La tarea no está en curso")
    task = order["tasks"][index]
    _move_vehicle(availability, order, "READY_FOR_SERVICE")
    completed_at = now_iso()
    duration = minutes_between(task["started_at"], completed_at)
    try:
        updated = repo.update(
            order_id,
            (IN_PROGRESS,),
            remove=("active_task_id",),
            set_expressions=(
                f"tasks[{index}].completed_at = :completed",
                f"tasks[{index}].duration_min = :duration",
            ),
            values={":completed": completed_at, ":duration": duration, ":task_id": task_id},
            condition="active_task_id = :task_id",
        )
    except InvalidTransition as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "La tarea ya no está en curso") from exc
    publish(
        publisher,
        "MaintenanceTaskCompleted",
        {
            "order_id": order_id,
            "vehicle_id": order["vehicle_id"],
            "task_id": task_id,
            "task_type": task["type"],
            "duration_min": duration,
        },
    )
    return updated


@app.post(
    "/maintenance-orders/{order_id}/return-to-service", response_model=Order, tags=["maintenance"]
)
def return_to_service(
    order_id: str,
    payload: ReturnRequest,
    _: Principal = Staff,
    repo: MaintenanceRepository = Depends(get_repository),
    availability: AvailabilityClient = Depends(get_availability),
    publisher=Depends(get_publisher),
):
    """Reincorpora el vehículo en `zone_id` (T13 `-> AVAILABLE`) y completa la orden."""
    order = _load(repo, order_id)
    _require(order, (IN_PROGRESS,), "reincorporar el vehículo de")
    if order.get("active_task_id"):
        raise HTTPException(status.HTTP_409_CONFLICT, "Hay una tarea en curso")
    _move_vehicle(availability, order, "AVAILABLE", zone_id=payload.zone_id)
    returned_at = now_iso()
    out_of_service = minutes_between(order.get("withdrawn_at"), returned_at)
    try:
        updated = repo.close(
            order,
            (IN_PROGRESS,),
            set_fields={
                "status": COMPLETED,
                "returned_at": returned_at,
                "return_zone_id": payload.zone_id,
                "out_of_service_min": out_of_service,
            },
            condition="attribute_not_exists(active_task_id)",
        )
    except InvalidTransition as exc:
        raise _conflict(repo.get(order_id), "reincorporar el vehículo de") from exc
    publish(
        publisher,
        "VehicleReturnedToService",
        {
            "order_id": order_id,
            "vehicle_id": order["vehicle_id"],
            "zone_id": payload.zone_id,
            "out_of_service_min": out_of_service,
        },
    )
    return updated


@app.post("/maintenance-orders/{order_id}/cancel", response_model=Order, tags=["maintenance"])
def cancel_order(
    order_id: str,
    _: Principal = Staff,
    repo: MaintenanceRepository = Depends(get_repository),
):
    """Cancela una orden que aún no ha retirado el vehículo (`OPEN`/`ASSIGNED`)."""
    order = _load(repo, order_id)
    _require(order, (OPEN, ASSIGNED), "cancelar")
    try:
        return repo.close(
            order, (OPEN, ASSIGNED), set_fields={"status": CANCELLED, "cancelled_at": now_iso()}
        )
    except InvalidTransition as exc:
        raise _conflict(repo.get(order_id), "cancelar") from exc
