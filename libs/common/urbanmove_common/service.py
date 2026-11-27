"""Fábrica de aplicaciones FastAPI con la configuración común a todos los microservicios.

Incluye: logging JSON, middleware de correlation id, `/health`, `/ready`, traducción de
`DependencyUnavailable` a 503 y arranque/parada del consumidor de eventos (si lo hay).
"""

import logging
import os
from collections.abc import Callable
from contextlib import asynccontextmanager

import boto3
from botocore.config import Config
from fastapi import FastAPI, Request, Response, status
from fastapi.responses import JSONResponse

from urbanmove_common.consumer import EventConsumer
from urbanmove_common.correlation import CorrelationIdMiddleware
from urbanmove_common.http import DependencyUnavailable
from urbanmove_common.logging import configure_logging

AWS_CONFIG = Config(
    retries={"max_attempts": 3, "mode": "standard"}, connect_timeout=2, read_timeout=5
)


def dynamodb_table(env_var: str, default: str):
    return boto3.resource("dynamodb", config=AWS_CONFIG).Table(os.environ.get(env_var, default))


def create_app(
    service_name: str,
    title: str,
    description: str,
    *,
    readiness_check: Callable[[], None] | None = None,
    consumer_factory: Callable[[], EventConsumer] | None = None,
    on_startup: Callable[[], None] | None = None,
) -> FastAPI:
    """Crea la app. El consumidor solo arranca si `ENABLE_CONSUMER` no es "false"."""
    logger = configure_logging(service_name, os.environ.get("LOG_LEVEL", "INFO"))
    state: dict[str, EventConsumer | None] = {"consumer": None}

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if on_startup:
            on_startup()
        enabled = os.environ.get("ENABLE_CONSUMER", "true").lower() != "false"
        if consumer_factory and enabled:
            consumer = consumer_factory()
            consumer.start()
            state["consumer"] = consumer
        yield
        if state["consumer"]:
            state["consumer"].stop()

    app = FastAPI(title=title, description=description, version="0.1.0", lifespan=lifespan)
    app.add_middleware(CorrelationIdMiddleware)

    @app.exception_handler(DependencyUnavailable)
    async def dependency_unavailable(_: Request, exc: DependencyUnavailable):
        logger.error(
            "Dependencia no disponible",
            extra={"extra_fields": {"dependency": exc.service, "reason": exc.reason}},
        )
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": f"Servicio {exc.service} no disponible temporalmente"},
        )

    @app.get("/health", tags=["health"])
    def health() -> dict:
        """Liveness: el proceso responde."""
        consumer = state["consumer"]
        body: dict = {"status": "ok", "service": service_name}
        if consumer is not None:
            body["consumer"] = {"alive": consumer.alive, **consumer.stats}
        return body

    @app.get("/ready", tags=["health"])
    def ready(response: Response) -> dict:
        """Readiness: el servicio puede acceder a sus dependencias propias."""
        try:
            if readiness_check:
                readiness_check()
        except Exception:
            logging.getLogger(service_name).exception("Readiness check fallido")
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
            return {"status": "unavailable", "service": service_name}
        return {"status": "ready", "service": service_name}

    return app
