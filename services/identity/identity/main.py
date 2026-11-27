"""Microservicio Identidad: registro, login y emisión de JWT con roles."""

import logging
import os
from functools import lru_cache
from typing import Literal

from fastapi import Depends, HTTPException, status
from pydantic import BaseModel, EmailStr, Field

from identity.repository import EmailAlreadyRegistered, IdentityRepository, verify_password
from urbanmove_common.auth import Principal, Role, create_token, get_principal, require_roles
from urbanmove_common.events import EventPublisher, build_event
from urbanmove_common.service import create_app, dynamodb_table

SERVICE = "identity"
TOKEN_TTL_MINUTES = int(os.environ.get("TOKEN_TTL_MINUTES", "60"))
logger = logging.getLogger(SERVICE)


@lru_cache
def get_repository() -> IdentityRepository:
    return IdentityRepository(dynamodb_table("IDENTITY_TABLE", "urbanmove-identity"))


@lru_cache
def get_publisher() -> EventPublisher:
    return EventPublisher()


def bootstrap_admin() -> None:
    """Crea el administrador inicial si se definen BOOTSTRAP_ADMIN_EMAIL/PASSWORD."""
    email = os.environ.get("BOOTSTRAP_ADMIN_EMAIL")
    password = os.environ.get("BOOTSTRAP_ADMIN_PASSWORD")
    if not email or not password:
        return
    repo = get_repository()
    try:
        if repo.get_by_email(email) is None:
            repo.create(email, "Administrador", password, Role.ADMIN)
            logger.info("Administrador inicial creado")
    except EmailAlreadyRegistered:
        pass
    except Exception:
        logger.exception("No se pudo crear el administrador inicial")


app = create_app(
    SERVICE,
    "UrbanMove - Identidad",
    "Autenticación, sesiones mediante JWT y roles (USER, MAINTENANCE, ADMIN).",
    readiness_check=lambda: get_repository().ping(),
    on_startup=bootstrap_admin,
)


class RegisterRequest(BaseModel):
    email: EmailStr
    name: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=8, max_length=128)


class StaffRequest(RegisterRequest):
    role: Literal["MAINTENANCE", "ADMIN"]


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class UserOut(BaseModel):
    user_id: str
    email: str
    name: str
    role: str


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserOut


def _register(payload: RegisterRequest, role: str, repo: IdentityRepository, publisher) -> UserOut:
    try:
        creds = repo.create(payload.email, payload.name, payload.password, role)
    except EmailAlreadyRegistered as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "El email ya está registrado") from exc
    user = UserOut(user_id=creds.user_id, email=creds.email, name=creds.name, role=creds.role)
    try:
        publisher.publish(build_event("UserRegistered", SERVICE, user.model_dump()))
    except Exception:
        # El usuario ya existe; el perfil puede crearse más tarde reprocesando. No se falla la petición.
        logger.exception(
            "No se pudo publicar UserRegistered",
            extra={"extra_fields": {"user_id": creds.user_id}},
        )
    return user


@app.post("/auth/register", response_model=UserOut, status_code=201, tags=["auth"])
def register(
    payload: RegisterRequest,
    repo: IdentityRepository = Depends(get_repository),
    publisher=Depends(get_publisher),
):
    """Alta de usuario final (rol USER). Emite `UserRegistered`."""
    return _register(payload, Role.USER, repo, publisher)


@app.post("/auth/staff", response_model=UserOut, status_code=201, tags=["auth"])
def register_staff(
    payload: StaffRequest,
    _: Principal = Depends(require_roles(Role.ADMIN)),
    repo: IdentityRepository = Depends(get_repository),
    publisher=Depends(get_publisher),
):
    """Alta de personal de mantenimiento o administración (solo ADMIN)."""
    return _register(payload, payload.role, repo, publisher)


@app.post("/auth/login", response_model=TokenOut, tags=["auth"])
def login(payload: LoginRequest, repo: IdentityRepository = Depends(get_repository)):
    creds = repo.get_by_email(payload.email)
    if creds is None or not verify_password(payload.password, creds.password_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Credenciales incorrectas")
    token = create_token(creds.user_id, Role(creds.role), creds.email, TOKEN_TTL_MINUTES)
    user = UserOut(user_id=creds.user_id, email=creds.email, name=creds.name, role=creds.role)
    return TokenOut(access_token=token, expires_in=TOKEN_TTL_MINUTES * 60, user=user)


@app.get("/auth/me", response_model=UserOut, tags=["auth"])
def me(
    principal: Principal = Depends(get_principal),
    repo: IdentityRepository = Depends(get_repository),
):
    creds = repo.get(principal.subject)
    if creds is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Usuario no encontrado")
    return UserOut(user_id=creds.user_id, email=creds.email, name=creds.name, role=creds.role)
