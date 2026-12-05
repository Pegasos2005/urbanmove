"""Lambda `maintenance-detector`.

Disparada por la cola SQS `maintenance-detector`, que recibe `TelemetryReported` e
`IncidentReported`. Aplica las reglas de `docs/architecture/reglas-negocio.md` y publica alertas
en el bus:

- `battery_pct < BATTERY_LOW_THRESHOLD` → `VehicleBatteryLow`.
- `uses_since_revision >= USES_BEFORE_REVISION` → `VehicleMaintenanceRequired` (`reason=USAGE`).
- `IncidentReported` de tipo `BREAKDOWN`, `VANDALISM` o `LOCKED` →
  `VehicleMaintenanceRequired` (`reason=INCIDENT`).

Las alertas conservan el `correlation_id` del evento de origen.

**Duplicados.** La Lambda no guarda estado: cada lectura que siga por debajo del umbral vuelve a
generar la alerta, y un reintento de SQS puede publicarla dos veces. No es un problema porque los
consumidores son idempotentes: `maintenance` añade el motivo a la orden abierta del vehículo (una
por vehículo) y `availability` descarta T8 si el vehículo ya no está `AVAILABLE`.

Respuesta con fallo parcial de lote (`ReportBatchItemFailures`): solo se reintentan los mensajes
que fallan (formato inválido o error al publicar); tras 5 intentos, SQS los mueve a la DLQ.
"""

import json
import os
from typing import Any

from urbanmove_common.consumer import parse_message
from urbanmove_common.context import set_correlation_id
from urbanmove_common.events import EventPublisher, build_event
from urbanmove_common.logging import configure_logging

FUNCTION = "maintenance-detector"
logger = configure_logging(FUNCTION, os.environ.get("LOG_LEVEL", "INFO"))

# Incidencias que impiden usar el vehículo (MISSING y OTHER no generan orden automática).
BLOCKING_INCIDENTS = ("BREAKDOWN", "VANDALISM", "LOCKED")

_publisher: EventPublisher | None = None


def get_publisher() -> EventPublisher:
    """Publicador reutilizado entre invocaciones del mismo contenedor Lambda."""
    global _publisher
    if _publisher is None:
        _publisher = EventPublisher()
    return _publisher


def battery_threshold() -> float:
    return float(os.environ.get("BATTERY_LOW_THRESHOLD", "20"))


def uses_before_revision() -> int:
    return int(os.environ.get("USES_BEFORE_REVISION", "50"))


def detect(envelope: dict[str, Any]) -> list[dict[str, Any]]:
    """Alertas (eventos ya construidos) que provoca un evento de entrada. Sin efectos laterales."""
    event_type = envelope["event_type"]
    data = envelope["data"]
    vehicle_id = data["vehicle_id"]
    correlation_id = envelope.get("correlation_id")
    alerts: list[tuple[str, dict[str, Any]]] = []

    if event_type == "TelemetryReported":
        battery = data.get("battery_pct")
        threshold = battery_threshold()
        if battery is not None and battery < threshold:
            alerts.append(
                (
                    "VehicleBatteryLow",
                    {"vehicle_id": vehicle_id, "battery_pct": battery, "threshold": threshold},
                )
            )
        uses = data.get("uses_since_revision")
        limit = uses_before_revision()
        if uses is not None and uses >= limit:
            alerts.append(
                (
                    "VehicleMaintenanceRequired",
                    {
                        "vehicle_id": vehicle_id,
                        "reason": "USAGE",
                        "details": {"uses_since_revision": uses, "threshold": limit},
                    },
                )
            )
    elif event_type == "IncidentReported":
        if data.get("kind") in BLOCKING_INCIDENTS:
            alerts.append(
                (
                    "VehicleMaintenanceRequired",
                    {
                        "vehicle_id": vehicle_id,
                        "reason": "INCIDENT",
                        "details": {
                            "incident_id": data.get("incident_id"),
                            "kind": data["kind"],
                            "description": data.get("description"),
                        },
                    },
                )
            )
    else:
        logger.warning(
            "Tipo de evento no esperado; se ignora",
            extra={"extra_fields": {"event_type": event_type}},
        )

    return [
        build_event(alert_type, FUNCTION, alert_data, correlation_id=correlation_id)
        for alert_type, alert_data in alerts
    ]


def process(envelope: dict[str, Any]) -> list[str]:
    """Detecta y publica. Devuelve los tipos de alerta publicados."""
    published = []
    for alert in detect(envelope):
        get_publisher().publish(alert)
        published.append(alert["event_type"])
        logger.info(
            "Alerta publicada",
            extra={
                "extra_fields": {
                    "alert": alert["event_type"],
                    "vehicle_id": alert["data"]["vehicle_id"],
                    "trigger": envelope["event_type"],
                    "trigger_event_id": envelope.get("event_id"),
                }
            },
        )
    return published


def handler(event: dict[str, Any], context: Any = None) -> dict[str, list[dict[str, str]]]:
    failures = []
    for record in event.get("Records", []):
        message_id = record["messageId"]
        try:
            envelope = parse_message(record["body"])
            set_correlation_id(envelope.get("correlation_id"))
            process(envelope)
        except (json.JSONDecodeError, KeyError):
            # Un mensaje mal formado no se arreglará reintentando: acabará en la DLQ.
            logger.exception(
                "Mensaje con formato inválido", extra={"extra_fields": {"message_id": message_id}}
            )
            failures.append({"itemIdentifier": message_id})
        except Exception:
            logger.exception(
                "Error publicando alerta; se reintentará",
                extra={"extra_fields": {"message_id": message_id}},
            )
            failures.append({"itemIdentifier": message_id})
        finally:
            set_correlation_id(None)
    return {"batchItemFailures": failures}
