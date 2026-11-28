"""Microservicio Inventario.

Registra los activos de la flota (compras e incorporaciones) y sus bajas definitivas. No guarda
el estado operativo: al registrar un vehículo publica `VehiclePurchased` y `availability` crea
su ítem `AVAILABLE` en la zona inicial (T1); al retirarlo publica `VehicleRetired` (T15).
"""

import logging
import time
import uuid
from datetime import UTC, date, datetime
from enum import StrEnum
from functools import lru_cache
from typing import Any

from fastapi import Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from inventory.repository import (
    ACTIVE,
    AlreadyRetired,
    InventoryRepository,
    VehicleAlreadyExists,
    VehicleNotFound,
)
from urbanmove_common.auth import Principal, Role, require_roles
from urbanmove_common.clients import ZonesClient
from urbanmove_common.events import EventPublisher, build_event
from urbanmove_common.service import create_app, dynamodb_table

SERVICE = "inventory"
logger = logging.getLogger(SERVICE)

# Reintentos ante colisión del identificador generado (bike-xxxx).
ID_ATTEMPTS = 5


class VehicleType(StrEnum):
    BIKE = "BIKE"
    SCOOTER = "SCOOTER"


@lru_cache
def get_repository() -> InventoryRepository:
    return InventoryRepository(dynamodb_table("INVENTORY_TABLE", "urbanmove-inventory"))


@lru_cache
def get_publisher() -> EventPublisher:
    return EventPublisher()


@lru_cache
def get_zones() -> ZonesClient:
    return ZonesClient.from_env(SERVICE)


app = create_app(
    SERVICE,
    "UrbanMove - Inventario",
    "Activos de la flota: registro de compras/incorporaciones y bajas definitivas.",
    readiness_check=lambda: get_repository().ping(),
)


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat()


def publish(publisher, event_type: str, data: dict[str, Any]) -> None:
    """Publica tras persistir. Un fallo se registra con correlation_id (ver ADR-0002)."""
    try:
        publisher.publish(build_event(event_type, SERVICE, data))
    except Exception:
        logger.exception(
            "No se pudo publicar evento", extra={"extra_fields": {"event_type": event_type}}
        )


# ---------------------------------------------------------------------------- modelos


class VehicleCreate(BaseModel):
    type: VehicleType
    model: str = Field(min_length=1, max_length=100)
    purchase_date: date
    price_eur: float = Field(ge=0, le=100_000)
    initial_zone_id: str = Field(min_length=1)
    vehicle_id: str | None = Field(
        default=None, min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9-]*$"
    )


class VehicleRetire(BaseModel):
    reason: str = Field(default="END_OF_LIFE", min_length=1, max_length=200)


class Vehicle(BaseModel):
    vehicle_id: str
    type: VehicleType
    model: str
    purchase_date: str
    price_eur: float
    initial_zone_id: str
    status: str
    created_at: str
    updated_at: str
    retired_at: str | None = None
    retire_reason: str | None = None


# ---------------------------------------------------------------------------- API


def _validate_zone(zones: ZonesClient, zone_id: str) -> None:
    """422 si la zona no existe. Si zones no responde se acepta y se registra un aviso."""
    try:
        zone = zones.get_zone(zone_id)
    except Exception:
        logger.warning(
            "zones no disponible: se registra el vehículo sin validar la zona",
            extra={"extra_fields": {"zone_id": zone_id}},
        )
        return
    if zone is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"La zona {zone_id} no existe")


def _new_id(vehicle_type: VehicleType) -> str:
    return f"{vehicle_type.value.lower()}-{uuid.uuid4().hex[:4]}"


@app.post("/inventory/vehicles", response_model=Vehicle, status_code=201, tags=["inventory"])
def register_vehicle(
    payload: VehicleCreate,
    _: Principal = Depends(require_roles(Role.MAINTENANCE)),
    repo: InventoryRepository = Depends(get_repository),
    zones: ZonesClient = Depends(get_zones),
    publisher=Depends(get_publisher),
):
    _validate_zone(zones, payload.initial_zone_id)
    now = iso(time.time())
    item = {
        "type": payload.type.value,
        "model": payload.model,
        "purchase_date": payload.purchase_date.isoformat(),
        "price_eur": payload.price_eur,
        "initial_zone_id": payload.initial_zone_id,
        "status": ACTIVE,
        "created_at": now,
        "updated_at": now,
    }
    if payload.vehicle_id:
        item["vehicle_id"] = payload.vehicle_id
        try:
            repo.create(item)
        except VehicleAlreadyExists as exc:
            raise HTTPException(
                status.HTTP_409_CONFLICT, f"El vehículo {payload.vehicle_id} ya existe"
            ) from exc
    else:
        for attempt in range(ID_ATTEMPTS):
            item["vehicle_id"] = _new_id(payload.type)
            try:
                repo.create(item)
                break
            except VehicleAlreadyExists:
                if attempt == ID_ATTEMPTS - 1:
                    raise

    logger.info("Vehículo registrado", extra={"extra_fields": {"vehicle_id": item["vehicle_id"]}})
    publish(
        publisher,
        "VehiclePurchased",
        {
            "vehicle_id": item["vehicle_id"],
            "type": item["type"],
            "model": item["model"],
            "purchase_date": item["purchase_date"],
            "price_eur": item["price_eur"],
            "initial_zone_id": item["initial_zone_id"],
        },
    )
    return item


@app.get("/inventory/vehicles", response_model=list[Vehicle], tags=["inventory"])
def list_vehicles(
    vehicle_type: VehicleType | None = Query(default=None, alias="type"),
    _: Principal = Depends(require_roles(Role.MAINTENANCE)),
    repo: InventoryRepository = Depends(get_repository),
):
    return repo.list(vehicle_type.value if vehicle_type else None)


@app.get("/inventory/vehicles/{vehicle_id}", response_model=Vehicle, tags=["inventory"])
def get_vehicle(
    vehicle_id: str,
    _: Principal = Depends(require_roles(Role.MAINTENANCE)),
    repo: InventoryRepository = Depends(get_repository),
):
    vehicle = repo.get(vehicle_id)
    if vehicle is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Vehículo {vehicle_id} no encontrado")
    return vehicle


@app.post("/inventory/vehicles/{vehicle_id}/retire", response_model=Vehicle, tags=["inventory"])
def retire_vehicle(
    vehicle_id: str,
    payload: VehicleRetire | None = None,
    _: Principal = Depends(require_roles(Role.ADMIN)),
    repo: InventoryRepository = Depends(get_repository),
    publisher=Depends(get_publisher),
):
    reason = (payload or VehicleRetire()).reason
    try:
        vehicle = repo.retire(vehicle_id, reason, iso(time.time()))
    except VehicleNotFound as exc:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"Vehículo {vehicle_id} no encontrado"
        ) from exc
    except AlreadyRetired as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"El vehículo {vehicle_id} ya estaba retirado"
        ) from exc
    publish(publisher, "VehicleRetired", {"vehicle_id": vehicle_id, "reason": reason})
    return vehicle
