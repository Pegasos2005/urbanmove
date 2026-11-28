"""Tabla `urbanmove-inventory` (clave `vehicle_id`).

Guarda solo datos administrativos del activo (modelo, compra, estado ACTIVE/RETIRED). El estado
operativo (AVAILABLE, RESERVED...) lo lleva `availability` (ADR-0001).
"""

from typing import Any

from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

from urbanmove_common.dynamo import from_dynamo, is_condition_failure, to_dynamo

ACTIVE, RETIRED = "ACTIVE", "RETIRED"


class VehicleAlreadyExists(Exception):
    pass


class VehicleNotFound(Exception):
    pass


class AlreadyRetired(Exception):
    pass


class InventoryRepository:
    def __init__(self, table) -> None:
        self.table = table

    def create(self, item: dict[str, Any]) -> None:
        try:
            self.table.put_item(
                Item=to_dynamo(item), ConditionExpression="attribute_not_exists(vehicle_id)"
            )
        except ClientError as exc:
            if is_condition_failure(exc):
                raise VehicleAlreadyExists(item["vehicle_id"]) from exc
            raise

    def get(self, vehicle_id: str) -> dict[str, Any] | None:
        item = self.table.get_item(Key={"vehicle_id": vehicle_id}, ConsistentRead=True)
        return from_dynamo(item["Item"]) if "Item" in item else None

    def list(self, vehicle_type: str | None = None) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {}
        if vehicle_type:
            kwargs["FilterExpression"] = Attr("type").eq(vehicle_type)
        items: list[dict[str, Any]] = []
        while True:
            page = self.table.scan(**kwargs)
            items.extend(page.get("Items", []))
            if "LastEvaluatedKey" not in page:
                break
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
        return sorted(from_dynamo(items), key=lambda i: i["vehicle_id"])

    def retire(self, vehicle_id: str, reason: str, now_iso: str) -> dict[str, Any]:
        """ACTIVE -> RETIRED con escritura condicional."""
        try:
            result = self.table.update_item(
                Key={"vehicle_id": vehicle_id},
                UpdateExpression=(
                    "SET #s = :retired, retired_at = :now, retire_reason = :reason, "
                    "updated_at = :now"
                ),
                ConditionExpression="attribute_exists(vehicle_id) AND #s = :active",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={
                    ":retired": RETIRED,
                    ":active": ACTIVE,
                    ":now": now_iso,
                    ":reason": reason,
                },
                ReturnValues="ALL_NEW",
            )
        except ClientError as exc:
            if not is_condition_failure(exc):
                raise
            if self.get(vehicle_id) is None:
                raise VehicleNotFound(vehicle_id) from exc
            raise AlreadyRetired(vehicle_id) from exc
        return from_dynamo(result["Attributes"])

    def ping(self) -> None:
        self.table.load()
