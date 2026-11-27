"""Ayudas para escrituras condicionales y transacciones en DynamoDB."""

import json
from decimal import Decimal
from typing import Any

from botocore.exceptions import ClientError


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    return str(value)


def to_dynamo(data: Any) -> Any:
    """Convierte floats (y Decimals) a Decimal numérico; DynamoDB no acepta float."""
    return json.loads(json.dumps(data, default=_json_default), parse_float=Decimal)


def from_dynamo(data: Any) -> Any:
    """Convierte Decimal a int/float para serializar a JSON."""
    if isinstance(data, list):
        return [from_dynamo(v) for v in data]
    if isinstance(data, dict):
        return {k: from_dynamo(v) for k, v in data.items()}
    if isinstance(data, Decimal):
        return int(data) if data == data.to_integral_value() else float(data)
    return data


def is_condition_failure(exc: ClientError) -> bool:
    """True si la escritura (simple o transaccional) falló solo por una condición."""
    error = exc.response.get("Error", {})
    if error.get("Code") == "ConditionalCheckFailedException":
        return True
    if error.get("Code") == "TransactionCanceledException":
        reasons = exc.response.get("CancellationReasons", [])
        codes = {r.get("Code") for r in reasons}
        return "ConditionalCheckFailed" in codes and codes <= {"ConditionalCheckFailed", "None"}
    return False


def failed_condition_indexes(exc: ClientError) -> list[int]:
    """Posiciones de los elementos de una transacción cuya condición falló."""
    reasons = exc.response.get("CancellationReasons", [])
    return [i for i, r in enumerate(reasons) if r.get("Code") == "ConditionalCheckFailed"]
