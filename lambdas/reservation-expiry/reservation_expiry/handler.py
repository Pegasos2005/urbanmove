"""Lambda `reservation-expiry`.

Disparada por la cola SQS `reservation-expiry`, que recibe `VehicleReserved` y
`ReservationConfirmed` con un retraso igual al TTL de la reserva (600 s). Para cada mensaje
llama a `POST /reservations/{id}/expire` del servicio de reservas, que solo expira si la reserva
sigue activa y su `expires_at` ya ha pasado (operación idempotente).

Respuesta con fallo parcial de lote (`ReportBatchItemFailures`): solo se reintentan los mensajes
que fallan por un error transitorio; tras 5 intentos, SQS los mueve a la DLQ.
"""

import json
import os
from typing import Any

from urbanmove_common.consumer import parse_message
from urbanmove_common.context import set_correlation_id
from urbanmove_common.http import ServiceClient
from urbanmove_common.logging import configure_logging

FUNCTION = "reservation-expiry"
logger = configure_logging(FUNCTION, os.environ.get("LOG_LEVEL", "INFO"))

_client: ServiceClient | None = None


class ExpiryError(Exception):
    """Respuesta inesperada del servicio de reservas; el mensaje debe reintentarse."""


def get_client() -> ServiceClient:
    """Cliente reutilizado entre invocaciones del mismo contenedor Lambda."""
    global _client
    if _client is None:
        _client = ServiceClient(
            "reservations",
            os.environ.get("RESERVATIONS_URL", "http://reservations:8000"),
            FUNCTION,
            retries=int(os.environ.get("HTTP_RETRIES", "1")),
        )
    return _client


def expire(envelope: dict[str, Any]) -> dict[str, Any] | None:
    reservation_id = envelope["data"]["reservation_id"]
    fields = {"reservation_id": reservation_id, "trigger": envelope.get("event_type")}
    response = get_client().post(f"/reservations/{reservation_id}/expire")
    if response.status_code == 404:
        logger.warning("Reserva inexistente; se descarta", extra={"extra_fields": fields})
        return None
    if response.status_code != 200:
        raise ExpiryError(f"HTTP {response.status_code}: {response.text[:200]}")
    result = response.json()
    logger.info(
        "Reserva expirada" if result["expired"] else "Reserva no expirada (no-op)",
        extra={"extra_fields": {**fields, "status": result["status"]}},
    )
    return result


def handler(event: dict[str, Any], context: Any = None) -> dict[str, list[dict[str, str]]]:
    failures = []
    for record in event.get("Records", []):
        message_id = record["messageId"]
        try:
            envelope = parse_message(record["body"])
            set_correlation_id(envelope.get("correlation_id"))
            expire(envelope)
        except (json.JSONDecodeError, KeyError):
            # Un mensaje mal formado no se arreglará reintentando: a la DLQ para revisión.
            logger.exception(
                "Mensaje con formato inválido", extra={"extra_fields": {"message_id": message_id}}
            )
            failures.append({"itemIdentifier": message_id})
        except Exception:
            logger.exception(
                "Error expirando reserva; se reintentará",
                extra={"extra_fields": {"message_id": message_id}},
            )
            failures.append({"itemIdentifier": message_id})
        finally:
            set_correlation_id(None)
    return {"batchItemFailures": failures}
