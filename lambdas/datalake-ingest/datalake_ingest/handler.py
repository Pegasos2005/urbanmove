"""Lambda `datalake-ingest`.

Disparada por la cola SQS `datalake-ingest`, que recibe una copia de todos los eventos
`urbanmove.*`. Escribe cada evento en el Data Lake (S3) por zonas:

- raw/       tal como llega, particionado por fecha y servicio productor:
             raw/year=YYYY/month=MM/day=DD/source=<servicio>/<event_id>.json
- trusted/   validado contra el envelope y normalizado, particionado por tipo y fecha:
             trusted/event_type=<tipo>/year=YYYY/month=MM/day=DD/<event_id>.json
- quarantine/ eventos que no cumplen el esquema, con los errores, para revisión manual.

Es idempotente: la clave del objeto es el `event_id`, así que reprocesar un mensaje sobrescribe
el mismo objeto. Los errores de S3 se reintentan (fallo parcial de lote); los eventos inválidos no.
"""

import json
import logging
import os
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

import boto3
from jsonschema import Draft202012Validator, FormatChecker

from urbanmove_common.context import set_correlation_id
from urbanmove_common.events import SOURCE_PREFIX
from urbanmove_common.logging import configure_logging

FUNCTION = "datalake-ingest"
SCHEMA_PATH = Path(__file__).with_name("envelope.schema.json")
logger = configure_logging(FUNCTION, os.environ.get("LOG_LEVEL", "INFO"))


@lru_cache
def validator() -> Draft202012Validator:
    schema = json.loads(SCHEMA_PATH.read_text())
    return Draft202012Validator(schema, format_checker=FormatChecker())


@lru_cache
def s3_client():
    return boto3.client("s3")


def bucket() -> str:
    return os.environ.get("DATALAKE_BUCKET", "urbanmove-datalake-local")


def _date_partition(moment: datetime) -> str:
    return f"year={moment:%Y}/month={moment:%m}/day={moment:%d}"


def _service(source: str) -> str:
    return source.removeprefix(SOURCE_PREFIX) if isinstance(source, str) else "unknown"


def _parse_timestamp(value: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def raw_key(envelope: dict[str, Any], moment: datetime, fallback_id: str) -> str:
    event_id = envelope.get("event_id") or fallback_id
    service = _service(envelope.get("source"))
    return f"raw/{_date_partition(moment)}/source={service}/{event_id}.json"


def trusted_key(envelope: dict[str, Any], moment: datetime) -> str:
    return (
        f"trusted/event_type={envelope['event_type']}/{_date_partition(moment)}/"
        f"{envelope['event_id']}.json"
    )


def normalize(envelope: dict[str, Any], moment: datetime) -> dict[str, Any]:
    return {
        **envelope,
        "timestamp": moment.isoformat(),
        "service": _service(envelope["source"]),
        "ingested_at": datetime.now(UTC).isoformat(),
    }


def validation_errors(envelope: Any) -> list[str]:
    if not isinstance(envelope, dict):
        return ["El evento no es un objeto JSON"]
    errors = [
        f"{'/'.join(map(str, e.path)) or '<raíz>'}: {e.message}"
        for e in validator().iter_errors(envelope)
    ]
    if not errors and _parse_timestamp(envelope["timestamp"]) is None:
        errors.append("timestamp: no es una fecha ISO 8601 válida")
    return errors


def _put(key: str, body: Any) -> None:
    data = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False, default=str)
    s3_client().put_object(
        Bucket=bucket(), Key=key, Body=data.encode(), ContentType="application/json"
    )


def ingest(record: dict[str, Any]) -> str:
    """Procesa un mensaje SQS. Devuelve la zona final: "trusted" o "quarantine"."""
    body = record["body"]
    now = datetime.now(UTC)
    try:
        payload = json.loads(body)
        envelope = payload.get("detail", payload) if isinstance(payload, dict) else payload
    except json.JSONDecodeError:
        envelope = None

    if isinstance(envelope, dict):
        set_correlation_id(envelope.get("correlation_id"))
    moment = (
        _parse_timestamp(envelope.get("timestamp")) if isinstance(envelope, dict) else None
    ) or now
    errors = validation_errors(envelope) if envelope is not None else ["Cuerpo no es JSON"]

    _put(raw_key(envelope if isinstance(envelope, dict) else {}, moment, record["messageId"]), body)

    if errors:
        key_id = (envelope or {}).get("event_id") if isinstance(envelope, dict) else None
        _put(
            f"quarantine/{_date_partition(now)}/{key_id or record['messageId']}.json",
            {"errors": errors, "message_id": record["messageId"], "body": body},
        )
        logger.error(
            "Evento inválido enviado a quarantine",
            extra={"extra_fields": {"errors": errors[:5], "message_id": record["messageId"]}},
        )
        return "quarantine"

    _put(trusted_key(envelope, moment), normalize(envelope, moment))
    logger.info(
        "Evento ingerido",
        extra={
            "extra_fields": {"event_type": envelope["event_type"], "event_id": envelope["event_id"]}
        },
    )
    return "trusted"


def handler(event: dict[str, Any], context: Any = None) -> dict[str, list[dict[str, str]]]:
    failures = []
    for record in event.get("Records", []):
        try:
            ingest(record)
        except Exception:
            logger.exception(
                "Error escribiendo en el Data Lake; se reintentará",
                extra={"extra_fields": {"message_id": record.get("messageId")}},
            )
            failures.append({"itemIdentifier": record["messageId"]})
        finally:
            set_correlation_id(None)
    return {"batchItemFailures": failures}


logging.getLogger("jsonschema").setLevel(logging.WARNING)
