"""Bloqueo "una operación activa por propietario" sobre la tabla propia de un servicio.

Se usa en reservations (1 reserva activa por usuario), rides (1 viaje en curso por usuario),
maintenance (1 orden abierta por vehículo) y relocation (1 orden abierta por zona destino). El bloqueo es un ítem
`<key_attr> = "<PREFIJO>#<owner_id>"` en la misma tabla, con `active_id` apuntando a la
entidad activa. Al no tener `user_id`/`vehicle_id`, no aparece en los GSI por propietario.

Un bloqueo huérfano (el proceso cayó entre crear el bloqueo y la entidad, o la entidad ya
terminó sin liberar) se recupera si la entidad referenciada no está activa.
"""

import time
from collections.abc import Callable

from botocore.exceptions import ClientError

from urbanmove_common.dynamo import is_condition_failure

STALE_AFTER_SECONDS = 60


class ActiveOperationExists(Exception):
    def __init__(self, active_id: str) -> None:
        super().__init__(active_id)
        self.active_id = active_id


class OwnerLock:
    """Bloqueo genérico; las subclases fijan el prefijo de la clave."""

    prefix = "LOCK#"

    def __init__(self, table, key_attr: str, is_active: Callable[[str], bool | None]) -> None:
        """is_active(id) -> True activa, False terminada, None no existe todavía."""
        self.table = table
        self.key_attr = key_attr
        self.is_active = is_active

    def key(self, owner_id: str) -> dict:
        return {self.key_attr: f"{self.prefix}{owner_id}"}

    def acquire(self, owner_id: str, operation_id: str) -> None:
        item = {**self.key(owner_id), "active_id": operation_id, "locked_at": int(time.time())}
        try:
            self.table.put_item(
                Item=item, ConditionExpression=f"attribute_not_exists({self.key_attr})"
            )
            return
        except ClientError as exc:
            if not is_condition_failure(exc):
                raise
        current = self.table.get_item(Key=self.key(owner_id), ConsistentRead=True).get("Item")
        if current is None:
            return self.acquire(owner_id, operation_id)
        active = self.is_active(current["active_id"])
        young = time.time() - int(current["locked_at"]) < STALE_AFTER_SECONDS
        if active or (active is None and young):
            raise ActiveOperationExists(current["active_id"])
        # Bloqueo huérfano: se reemplaza solo si nadie lo ha cambiado mientras tanto.
        try:
            self.table.put_item(
                Item=item,
                ConditionExpression="active_id = :old",
                ExpressionAttributeValues={":old": current["active_id"]},
            )
        except ClientError as exc:
            if is_condition_failure(exc):
                raise ActiveOperationExists(current["active_id"]) from exc
            raise

    def release(self, owner_id: str, operation_id: str) -> None:
        try:
            self.table.delete_item(
                Key=self.key(owner_id),
                ConditionExpression="active_id = :id",
                ExpressionAttributeValues={":id": operation_id},
            )
        except ClientError as exc:
            if not is_condition_failure(exc):
                raise

    def release_item(self, owner_id: str, operation_id: str) -> dict:
        """Elemento Delete para incluir en una transacción junto al cambio de estado."""
        return {
            "Delete": {
                "TableName": self.table.name,
                "Key": self.key(owner_id),
                "ConditionExpression": f"attribute_not_exists({self.key_attr}) OR active_id = :lock_id",
                "ExpressionAttributeValues": {":lock_id": operation_id},
            }
        }


class UserLock(OwnerLock):
    """Una operación activa por usuario (reservations, rides)."""

    prefix = "USERLOCK#"


class VehicleLock(OwnerLock):
    """Una operación activa por vehículo (maintenance)."""

    prefix = "VEHICLELOCK#"


class ZoneLock(OwnerLock):
    """Una operación activa por zona (relocation: una orden abierta por zona destino)."""

    prefix = "ZONELOCK#"
