"""Consumidor de eventos desde una cola SQS alimentada por una regla de EventBridge.

Semántica:
- Long polling (20 s). Cada mensaje es un evento de EventBridge; el envelope de
  UrbanMove está en `detail`.
- Si el handler termina bien, el mensaje se borra. Si lanza una excepción, NO se borra:
  vuelve a la cola al expirar el visibility timeout y, tras `maxReceiveCount`
  intentos, SQS lo mueve a la DLQ.
- Idempotencia: los handlers deben ser idempotentes (escrituras condicionales). Además,
  si se pasa un `ProcessedEvents`, se descartan los `event_id` ya procesados.
"""

import json
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import boto3
from botocore.exceptions import ClientError

from urbanmove_common.correlation import set_correlation_id

logger = logging.getLogger(__name__)

Handler = Callable[[dict[str, Any]], None]


class ProcessedEvents:
    """Registro de event_id procesados en una tabla DynamoDB (clave `event_id`, TTL `expires_at`)."""

    TTL_SECONDS = 7 * 24 * 3600

    def __init__(self, table) -> None:
        self.table = table

    def seen(self, event_id: str) -> bool:
        return "Item" in self.table.get_item(Key={"event_id": event_id})

    def mark(self, event_id: str, event_type: str) -> None:
        try:
            self.table.put_item(
                Item={
                    "event_id": event_id,
                    "event_type": event_type,
                    "expires_at": int(time.time()) + self.TTL_SECONDS,
                },
                ConditionExpression="attribute_not_exists(event_id)",
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise


def parse_message(body: str) -> dict[str, Any]:
    """Extrae el envelope UrbanMove de un mensaje SQS (EventBridge o envelope directo)."""
    payload = json.loads(body)
    return payload.get("detail", payload)


class EventConsumer:
    def __init__(
        self,
        queue_name: str,
        handlers: dict[str, Handler],
        *,
        processed: ProcessedEvents | None = None,
        sqs_client=None,
    ) -> None:
        self.queue_name = queue_name
        self.handlers = handlers
        self.processed = processed
        self.sqs = sqs_client or boto3.client("sqs")
        self._queue_url: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.stats = {"processed": 0, "failed": 0, "skipped": 0}

    @property
    def queue_url(self) -> str:
        if self._queue_url is None:
            self._queue_url = self.sqs.get_queue_url(QueueName=self.queue_name)["QueueUrl"]
        return self._queue_url

    def handle(self, event: dict[str, Any]) -> bool:
        """Procesa un evento. Devuelve True si se puede borrar el mensaje."""
        event_type = event.get("event_type", "?")
        event_id = event.get("event_id", "?")
        set_correlation_id(event.get("correlation_id"))
        try:
            handler = self.handlers.get(event_type)
            if handler is None:
                self.stats["skipped"] += 1
                return True
            if self.processed and self.processed.seen(event_id):
                logger.info("Evento duplicado descartado", extra=_fields(event))
                self.stats["skipped"] += 1
                return True
            handler(event)
            if self.processed:
                self.processed.mark(event_id, event_type)
            self.stats["processed"] += 1
            logger.info("Evento procesado", extra=_fields(event))
            return True
        except Exception:
            self.stats["failed"] += 1
            logger.exception("Error procesando evento; se reintentará", extra=_fields(event))
            return False
        finally:
            set_correlation_id(None)

    def poll_once(self, wait_seconds: int = 20) -> int:
        response = self.sqs.receive_message(
            QueueUrl=self.queue_url,
            MaxNumberOfMessages=10,
            WaitTimeSeconds=wait_seconds,
        )
        messages = response.get("Messages", [])
        for message in messages:
            try:
                event = parse_message(message["Body"])
            except (json.JSONDecodeError, KeyError):
                logger.error("Mensaje con formato inválido; se deja para la DLQ")
                continue
            if self.handle(event):
                self.sqs.delete_message(
                    QueueUrl=self.queue_url, ReceiptHandle=message["ReceiptHandle"]
                )
        return len(messages)

    def _run(self) -> None:
        logger.info("Consumidor iniciado", extra={"extra_fields": {"queue": self.queue_name}})
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception:
                logger.exception("Error leyendo la cola; reintento en 5 s")
                self._stop.wait(5)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=f"consumer-{self.queue_name}")
        self._thread.daemon = True
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()


def _fields(event: dict[str, Any]) -> dict[str, Any]:
    return {
        "extra_fields": {
            "event_type": event.get("event_type"),
            "event_id": event.get("event_id"),
        }
    }
