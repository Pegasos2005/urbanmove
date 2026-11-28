"""Autorización por roles para servicios FastAPI.

La lógica de tokens está en `urbanmove_common.tokens` (sin FastAPI) y se reexporta aquí por
comodidad.
"""

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from urbanmove_common.tokens import (
    Principal,
    Role,
    create_token,
    decode_token,
    service_token,
)

__all__ = [
    "Principal",
    "Role",
    "create_token",
    "decode_token",
    "ensure_self_or_admin",
    "get_principal",
    "require_roles",
    "service_token",
]

_bearer = HTTPBearer(auto_error=False)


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
