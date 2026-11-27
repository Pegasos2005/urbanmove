"""Autenticación con JWT (HS256) y autorización por roles.

`identity` emite los tokens; el resto de servicios solo los verifica con el secreto
compartido `JWT_SECRET` (en AWS, SSM Parameter Store). Las llamadas entre servicios y
desde Lambdas usan un token de rol SERVICE generado con `service_token()`.
"""

import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

ALGORITHM = "HS256"
ISSUER = "urbanmove-identity"
_bearer = HTTPBearer(auto_error=False)


class Role(StrEnum):
    USER = "USER"
    MAINTENANCE = "MAINTENANCE"
    ADMIN = "ADMIN"
    SERVICE = "SERVICE"


@dataclass(frozen=True)
class Principal:
    subject: str
    role: Role
    email: str | None = None

    def is_self_or_admin(self, user_id: str) -> bool:
        return self.role == Role.ADMIN or self.subject == user_id


def _secret() -> str:
    secret = os.environ.get("JWT_SECRET")
    if not secret:
        raise RuntimeError("JWT_SECRET no está configurado")
    return secret


def create_token(subject: str, role: Role, email: str | None = None, ttl_minutes: int = 60) -> str:
    now = datetime.now(UTC)
    claims = {
        "sub": subject,
        "role": str(role),
        "iss": ISSUER,
        "iat": now,
        "exp": now + timedelta(minutes=ttl_minutes),
    }
    if email:
        claims["email"] = email
    return jwt.encode(claims, _secret(), algorithm=ALGORITHM)


def service_token(service_name: str) -> str:
    """Token de corta duración para llamadas entre servicios."""
    return create_token(f"service:{service_name}", Role.SERVICE, ttl_minutes=5)


def decode_token(token: str) -> Principal:
    claims = jwt.decode(token, _secret(), algorithms=[ALGORITHM], issuer=ISSUER)
    return Principal(subject=claims["sub"], role=Role(claims["role"]), email=claims.get("email"))


def get_principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> Principal:
    if credentials is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Falta el token de autenticación")
    try:
        return decode_token(credentials.credentials)
    except jwt.PyJWTError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Token no válido o caducado") from exc


def require_roles(*roles: Role):
    """Dependencia FastAPI: exige uno de los roles indicados. ADMIN siempre pasa."""
    allowed = set(roles) | {Role.ADMIN}

    def dependency(principal: Principal = Depends(get_principal)) -> Principal:
        if principal.role not in allowed:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Rol insuficiente")
        return principal

    return dependency


def ensure_self_or_admin(principal: Principal, user_id: str) -> None:
    if principal.role == Role.SERVICE:
        return
    if not principal.is_self_or_admin(user_id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Solo puedes acceder a tus propios datos")
