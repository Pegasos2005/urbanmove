"""Microservicio Catálogo de zonas."""

import logging
import os
from functools import lru_cache

import boto3
from botocore.config import Config
from fastapi import Depends, FastAPI, HTTPException, Response, status

from urbanmove_common.correlation import CorrelationIdMiddleware
from urbanmove_common.logging import configure_logging
from zones.models import Zone, ZoneCreate, ZoneUpdate
from zones.repository import ZoneAlreadyExists, ZoneRepository

SERVICE_NAME = "zones"
logger = configure_logging(SERVICE_NAME, os.environ.get("LOG_LEVEL", "INFO"))

app = FastAPI(
    title="UrbanMove - Catálogo de zonas",
    version="0.1.0",
    description="Zonas de operación, restricciones de aparcamiento y metadatos geográficos.",
)
app.add_middleware(CorrelationIdMiddleware)


@lru_cache
def get_repository() -> ZoneRepository:
    dynamodb = boto3.resource(
        "dynamodb",
        config=Config(
            retries={"max_attempts": 3, "mode": "standard"}, connect_timeout=2, read_timeout=5
        ),
    )
    return ZoneRepository(dynamodb.Table(os.environ.get("ZONES_TABLE", "urbanmove-zones")))


@app.get("/health", tags=["health"])
def health() -> dict:
    """Liveness: el proceso responde."""
    return {"status": "ok", "service": SERVICE_NAME}


@app.get("/ready", tags=["health"])
def ready(response: Response, repo: ZoneRepository = Depends(get_repository)) -> dict:
    """Readiness: el servicio puede acceder a su almacenamiento."""
    try:
        repo.ping()
    except Exception:
        logger.exception("Readiness check fallido")
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "unavailable", "service": SERVICE_NAME}
    return {"status": "ready", "service": SERVICE_NAME}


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
def create_zone(payload: ZoneCreate, repo: ZoneRepository = Depends(get_repository)):
    try:
        zone = repo.create(Zone.model_validate(payload.model_dump()))
    except ZoneAlreadyExists as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"La zona {payload.zone_id} ya existe"
        ) from exc
    logging.getLogger(SERVICE_NAME).info(
        "Zona creada", extra={"extra_fields": {"zone_id": zone.zone_id}}
    )
    return zone


@app.patch("/zones/{zone_id}", response_model=Zone, tags=["zones"])
def update_zone(zone_id: str, payload: ZoneUpdate, repo: ZoneRepository = Depends(get_repository)):
    zone = repo.update(zone_id, payload.model_dump(exclude_none=True))
    if zone is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Zona {zone_id} no encontrada")
    return zone
