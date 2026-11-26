"""Envelope común de eventos de dominio y publicación en EventBridge.

Todos los eventos comparten estos campos (requisito del enunciado, sección 6):
event_id, event_type, schema_version, timestamp, source y correlation_id.
El payload específico de cada evento va en "data".
"""

import json
import logging
import os
import uuid
from datetime import UTC, datetime
from typing import Any

import boto3
from botocore.config import Config

from urbanmove_common.correlation import get_correlation_id

logger = logging.getLogger(__name__)

SOURCE_PREFIX = "urbanmove."


def build_event(
    event_type: str,
    source: str,
    data: dict[str, Any],
    *,
    schema_version: str = "1.0",
    correlation_id: str | None = None,
) -> dict[str, Any]:
    if not source.startswith(SOURCE_PREFIX):
        source = SOURCE_PREFIX + source
    return {
        "event_id": str(uuid.uuid4()),
        "event_type": event_type,
        "schema_version": schema_version,
        "timestamp": datetime.now(UTC).isoformat(),
        "source": source,
        "correlation_id": correlation_id or get_correlation_id(),
        "data": data,
    }


class EventPublisher:
    """Publica eventos en un bus de EventBridge.

    El endpoint se toma de AWS_ENDPOINT_URL si está definido (LocalStack).
    """

    def __init__(self, bus_name: str | None = None, client=None) -> None:
        self.bus_name = bus_name or os.environ.get("EVENT_BUS_NAME", "urbanmove-bus")
        self.client = client or boto3.client(
            "events",
            config=Config(
                retries={"max_attempts": 3, "mode": "standard"}, connect_timeout=2, read_timeout=5
            ),
        )

    def publish(self, event: dict[str, Any]) -> str:
        response = self.client.put_events(
            Entries=[
                {
                    "EventBusName": self.bus_name,
                    "Source": event["source"],
                    "DetailType": event["event_type"],
                    "Detail": json.dumps(event, default=str),
                }
            ]
        )
        if response.get("FailedEntryCount", 0):
            entry = response["Entries"][0]
            raise RuntimeError(
                f"Fallo al publicar {event['event_type']}: "
                f"{entry.get('ErrorCode')} {entry.get('ErrorMessage')}"
            )
        logger.info(
            "Evento publicado",
            extra={
                "extra_fields": {"event_type": event["event_type"], "event_id": event["event_id"]}
            },
        )
        return event["event_id"]
