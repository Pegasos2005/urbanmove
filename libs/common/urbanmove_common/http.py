"""Cliente HTTP entre servicios con timeouts, reintentos acotados y propagación de contexto."""

import logging
import time
from typing import Any

import httpx

from urbanmove_common.auth import service_token
from urbanmove_common.correlation import CORRELATION_HEADER, get_correlation_id

logger = logging.getLogger(__name__)


class DependencyUnavailable(Exception):
    """El servicio remoto no responde, da timeout o devuelve 5xx."""

    def __init__(self, service: str, reason: str) -> None:
        super().__init__(f"{service} no disponible: {reason}")
        self.service = service
        self.reason = reason


class ServiceClient:
    """Cliente para llamar a otro microservicio.

    - Timeout de conexión 2 s y de lectura 5 s.
    - Reintenta errores de red y 5xx con backoff exponencial (`retries` veces).
      Solo debe usarse con operaciones idempotentes (las de este proyecto lo son
      porque llevan un identificador de operación: reservation_id, ride_id...).
    - Devuelve la respuesta en 2xx/4xx; el llamante decide qué hacer con un 4xx.
    """

    def __init__(
        self,
        name: str,
        base_url: str,
        caller: str,
        *,
        retries: int = 2,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.name = name
        self.caller = caller
        self.retries = retries
        self._client = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(5.0, connect=2.0),
            transport=transport,
        )

    def request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers = {
            CORRELATION_HEADER: get_correlation_id(),
            "Authorization": f"Bearer {service_token(self.caller)}",
            **kwargs.pop("headers", {}),
        }
        last_error = "desconocido"
        for attempt in range(self.retries + 1):
            try:
                response = self._client.request(method, path, headers=headers, **kwargs)
            except httpx.HTTPError as exc:
                last_error = type(exc).__name__
            else:
                if response.status_code < 500:
                    return response
                last_error = f"HTTP {response.status_code}"
            logger.warning(
                "Fallo llamando a dependencia",
                extra={
                    "extra_fields": {
                        "dependency": self.name,
                        "path": path,
                        "attempt": attempt + 1,
                        "error": last_error,
                    }
                },
            )
            if attempt < self.retries:
                time.sleep(0.2 * 2**attempt)
        raise DependencyUnavailable(self.name, last_error)

    def get(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> httpx.Response:
        return self.request("POST", path, **kwargs)
