"""Emisión y verificación de JWT (HS256), sin dependencias de FastAPI.

`identity` emite los tokens de usuario; servicios y Lambdas generan tokens de rol SERVICE para
llamadas internas. El secreto compartido es `JWT_SECRET` (en AWS, SSM Parameter Store).
"""

import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

import jwt

ALGORITHM = "HS256"
ISSUER = "urbanmove-identity"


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
    """Token de corta duración para llamadas entre servicios o desde Lambdas."""
    return create_token(f"service:{service_name}", Role.SERVICE, ttl_minutes=5)


def decode_token(token: str) -> Principal:
    claims = jwt.decode(token, _secret(), algorithms=[ALGORITHM], issuer=ISSUER)
    return Principal(subject=claims["sub"], role=Role(claims["role"]), email=claims.get("email"))
