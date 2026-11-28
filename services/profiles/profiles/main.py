"""Microservicio Perfiles de usuario.

El perfil se crea de forma asíncrona al consumir `UserRegistered` (cola `profiles-events`).
No emite tokens ni gestiona sesiones: solo verifica los JWT emitidos por identity.
"""

import logging
import os
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any, Literal

from botocore.exceptions import ClientError
from fastapi import Depends, HTTPException, status
from pydantic import BaseModel, Field

from urbanmove_common.auth import Principal, Role, ensure_self_or_admin, require_roles
from urbanmove_common.consumer import EventConsumer
from urbanmove_common.dynamo import is_condition_failure
from urbanmove_common.service import create_app, dynamodb_table

SERVICE = "profiles"
logger = logging.getLogger(SERVICE)


class Profile(BaseModel):
    user_id: str
    email: str
    name: str
    phone: str | None = None
    preferred_vehicle_type: Literal["BIKE", "SCOOTER"] | None = None
    home_zone_id: str | None = None
    active: bool = True
    created_at: str
    updated_at: str


class ProfileUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    phone: str | None = Field(default=None, max_length=20)
    preferred_vehicle_type: Literal["BIKE", "SCOOTER"] | None = None
    home_zone_id: str | None = None


class ProfileRepository:
    def __init__(self, table) -> None:
        self.table = table

    def create_if_absent(self, user_id: str, email: str, name: str) -> bool:
        now = datetime.now(UTC).isoformat()
        try:
            self.table.put_item(
                Item={
                    "user_id": user_id,
                    "email": email,
                    "name": name,
                    "active": True,
                    "created_at": now,
                    "updated_at": now,
                },
                ConditionExpression="attribute_not_exists(user_id)",
            )
            return True
        except ClientError as exc:
            if is_condition_failure(exc):
                return False  # Ya existía: evento duplicado, no-op.
            raise

    def get(self, user_id: str) -> Profile | None:
        item = self.table.get_item(Key={"user_id": user_id}).get("Item")
        return Profile.model_validate(item) if item else None

    def update(self, user_id: str, changes: dict[str, Any]) -> Profile | None:
        changes = {**changes, "updated_at": datetime.now(UTC).isoformat()}
        try:
            result = self.table.update_item(
                Key={"user_id": user_id},
                UpdateExpression="SET " + ", ".join(f"#{k} = :{k}" for k in changes),
                ExpressionAttributeNames={f"#{k}": k for k in changes},
                ExpressionAttributeValues={f":{k}": v for k, v in changes.items()},
                ConditionExpression="attribute_exists(user_id)",
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if is_condition_failure(exc):
                return None
            raise
        return Profile.model_validate(result["Attributes"])

    def ping(self) -> None:
        self.table.load()


@lru_cache
def get_repository() -> ProfileRepository:
    return ProfileRepository(dynamodb_table("PROFILES_TABLE", "urbanmove-profiles"))


def make_handlers(repo: ProfileRepository) -> dict:
    def on_user_registered(event: dict[str, Any]) -> None:
        data = event["data"]
        created = repo.create_if_absent(data["user_id"], data["email"], data["name"])
        logger.info(
            "Perfil creado" if created else "Perfil ya existente",
            extra={"extra_fields": {"user_id": data["user_id"]}},
        )

    return {"UserRegistered": on_user_registered}


def build_consumer() -> EventConsumer:
    queue = os.environ.get("CONSUMER_QUEUE", "profiles-events")
    return EventConsumer(queue, make_handlers(get_repository()))


app = create_app(
    SERVICE,
    "UrbanMove - Perfiles de usuario",
    "Datos de usuario, preferencias y baja lógica. Se alimenta del evento UserRegistered.",
    readiness_check=lambda: get_repository().ping(),
    consumer_factory=build_consumer,
)


def _get_or_404(repo: ProfileRepository, user_id: str) -> Profile:
    profile = repo.get(user_id)
    if profile is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Perfil no encontrado")
    return profile


@app.get("/profiles/{user_id}", response_model=Profile, tags=["profiles"])
def get_profile(
    user_id: str,
    principal: Principal = Depends(require_roles(Role.USER, Role.MAINTENANCE)),
    repo: ProfileRepository = Depends(get_repository),
):
    if principal.role == Role.USER:
        ensure_self_or_admin(principal, user_id)
    return _get_or_404(repo, user_id)


@app.patch("/profiles/{user_id}", response_model=Profile, tags=["profiles"])
def update_profile(
    user_id: str,
    payload: ProfileUpdate,
    principal: Principal = Depends(require_roles(Role.USER)),
    repo: ProfileRepository = Depends(get_repository),
):
    ensure_self_or_admin(principal, user_id)
    changes = payload.model_dump(exclude_none=True)
    profile = repo.update(user_id, changes) if changes else repo.get(user_id)
    if profile is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Perfil no encontrado")
    return profile


@app.delete("/profiles/{user_id}", response_model=Profile, tags=["profiles"])
def deactivate_profile(
    user_id: str,
    principal: Principal = Depends(require_roles(Role.USER)),
    repo: ProfileRepository = Depends(get_repository),
):
    """Baja lógica: el perfil se conserva con `active=false`."""
    ensure_self_or_admin(principal, user_id)
    profile = repo.update(user_id, {"active": False})
    if profile is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Perfil no encontrado")
    return profile
