"""Middleware HTTP que propaga el identificador de correlación."""

import uuid

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from urbanmove_common.context import (
    CORRELATION_HEADER,
    correlation_id_var,
    get_correlation_id,
    set_correlation_id,
)

__all__ = [
    "CORRELATION_HEADER",
    "CorrelationIdMiddleware",
    "get_correlation_id",
    "set_correlation_id",
]


class CorrelationIdMiddleware(BaseHTTPMiddleware):
    """Lee X-Correlation-ID de la petición (o genera uno) y lo devuelve en la respuesta."""

    async def dispatch(self, request: Request, call_next) -> Response:
        cid = request.headers.get(CORRELATION_HEADER) or str(uuid.uuid4())
        token = correlation_id_var.set(cid)
        try:
            response = await call_next(request)
        finally:
            correlation_id_var.reset(token)
        response.headers[CORRELATION_HEADER] = cid
        return response
