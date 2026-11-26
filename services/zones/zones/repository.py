"""Acceso a la tabla DynamoDB propia del servicio (única dueña de la entidad Zone)."""

import json
from decimal import Decimal
from typing import Any

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

from zones.models import Zone


class ZoneAlreadyExists(Exception):
    pass


def _to_dynamo(data: dict[str, Any]) -> dict[str, Any]:
    # DynamoDB no acepta float; se convierten a Decimal.
    return json.loads(json.dumps(data), parse_float=Decimal)


class ZoneRepository:
    def __init__(self, table) -> None:
        self.table = table

    def create(self, zone: Zone) -> Zone:
        try:
            self.table.put_item(
                Item=_to_dynamo(zone.model_dump()),
                ConditionExpression=Attr("zone_id").not_exists(),
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise ZoneAlreadyExists(zone.zone_id) from exc
            raise
        return zone

    def get(self, zone_id: str) -> Zone | None:
        item = self.table.get_item(Key={"zone_id": zone_id}).get("Item")
        return Zone.model_validate(item) if item else None

    def list(self, only_active: bool = False) -> list[Zone]:
        kwargs: dict[str, Any] = {}
        if only_active:
            kwargs["FilterExpression"] = Attr("active").eq(True)
        items: list[dict] = []
        while True:
            page = self.table.scan(**kwargs)
            items.extend(page.get("Items", []))
            if "LastEvaluatedKey" not in page:
                break
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        return sorted((Zone.model_validate(i) for i in items), key=lambda z: z.zone_id)

    def update(self, zone_id: str, changes: dict[str, Any]) -> Zone | None:
        if not changes:
            return self.get(zone_id)
        names = {f"#{k}": k for k in changes}
        values = {f":{k}": v for k, v in _to_dynamo(changes).items()}
        try:
            result = self.table.update_item(
                Key={"zone_id": zone_id},
                UpdateExpression="SET " + ", ".join(f"#{k} = :{k}" for k in changes),
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
                ConditionExpression=Attr("zone_id").exists(),
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return None
            raise
        return Zone.model_validate(result["Attributes"])

    def ping(self) -> None:
        """Comprueba que la tabla es accesible (readiness)."""
        self.table.load()
