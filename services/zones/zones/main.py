"""Microservicio Catálogo de zonas."""

import logging
from functools import lru_cache

from fastapi import Depends, HTTPException, status

from urbanmove_common.auth import Principal, Role, require_roles
from urbanmove_common.service import create_app, dynamodb_table
from zones.models import Zone, ZoneCreate, ZoneUpdate
from zones.repository import ZoneAlreadyExists, ZoneRepository

SERVICE_NAME = "zones"
logger = logging.getLogger(SERVICE_NAME)


@lru_cache
def get_repository() -> ZoneRepository:
    return ZoneRepository(dynamodb_table("ZONES_TABLE", "urbanmove-zones"))


app = create_app(
    SERVICE_NAME,
    "UrbanMove - Catálogo de zonas",
    "Zonas de operación, restricciones de aparcamiento y metadatos geográficos.",
    readiness_check=lambda: get_repository().ping(),
)


@app.get("/zones", response_model=list[Zone], tags=["zones"])
def list_zones(only_active: bool = False, repo: ZoneRepository = Depends(get_repository)):
    return repo.list(only_active=only_active)


@app.get("/zones/{zone_id}", response_model=Zone, tags=["zones"])
def get_zone(zone_id: str, repo: ZoneRepository = Depends(get_repository)):
    zone = repo.get(zone_id)
    if zone is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Zona {zone_id} no encontrada")
    return zone


@app.post("/zones", response_model=Zone, status_code=status.HTTP_201_CREATED, tags=["zones"])
def create_zone(
    payload: ZoneCreate,
    _: Principal = Depends(require_roles(Role.ADMIN)),
    repo: ZoneRepository = Depends(get_repository),
):
    try:
        zone = repo.create(Zone.model_validate(payload.model_dump()))
    except ZoneAlreadyExists as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"La zona {payload.zone_id} ya existe"
        ) from exc
    logger.info("Zona creada", extra={"extra_fields": {"zone_id": zone.zone_id}})
    return zone


@app.patch("/zones/{zone_id}", response_model=Zone, tags=["zones"])
def update_zone(
    zone_id: str,
    payload: ZoneUpdate,
    _: Principal = Depends(require_roles(Role.ADMIN)),
    repo: ZoneRepository = Depends(get_repository),
):
    zone = repo.update(zone_id, payload.model_dump(exclude_none=True))
    if zone is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Zona {zone_id} no encontrada")
    return zone
