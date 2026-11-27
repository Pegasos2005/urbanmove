"""Utilidades para tests de los servicios (moto + publicador en memoria)."""

from typing import Any

import boto3

from urbanmove_common.tokens import Role, create_token


class FakePublisher:
    """Sustituto de EventPublisher que guarda los eventos en memoria."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def publish(self, event: dict[str, Any]) -> str:
        self.events.append(event)
        return event["event_id"]

    def types(self) -> list[str]:
        return [e["event_type"] for e in self.events]

    def last(self, event_type: str) -> dict[str, Any]:
        return next(e for e in reversed(self.events) if e["event_type"] == event_type)


def create_table(
    name: str,
    hash_key: str,
    range_key: str | None = None,
    gsis: list[tuple[str, str, str | None]] | None = None,
):
    """Crea una tabla DynamoDB on-demand (usar dentro de `mock_aws`).

    gsis: lista de (nombre_indice, hash_key, range_key|None). Todos los atributos son string.
    """
    attrs = {hash_key}
    schema = [{"AttributeName": hash_key, "KeyType": "HASH"}]
    if range_key:
        attrs.add(range_key)
        schema.append({"AttributeName": range_key, "KeyType": "RANGE"})
    kwargs: dict[str, Any] = {}
    if gsis:
        indexes = []
        for index_name, gsi_hash, gsi_range in gsis:
            attrs.add(gsi_hash)
            key = [{"AttributeName": gsi_hash, "KeyType": "HASH"}]
            if gsi_range:
                attrs.add(gsi_range)
                key.append({"AttributeName": gsi_range, "KeyType": "RANGE"})
            indexes.append(
                {"IndexName": index_name, "KeySchema": key, "Projection": {"ProjectionType": "ALL"}}
            )
        kwargs["GlobalSecondaryIndexes"] = indexes
    return boto3.resource("dynamodb", region_name="us-east-1").create_table(
        TableName=name,
        KeySchema=schema,
        AttributeDefinitions=[{"AttributeName": a, "AttributeType": "S"} for a in sorted(attrs)],
        BillingMode="PAY_PER_REQUEST",
        **kwargs,
    )


def auth_header(subject: str, role: Role = Role.USER) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_token(subject, role)}"}
