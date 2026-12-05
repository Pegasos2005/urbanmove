"""Clientes tipados de las APIs internas, según los contratos de docs/api/endpoints.md.

Se comparten aquí para que todos los consumidores de un servicio interpreten su contrato
de la misma forma. Solo traducen HTTP <-> objetos; no contienen lógica de negocio.
"""

import os
from dataclasses import dataclass
from typing import Any

import httpx

from urbanmove_common.http import ServiceClient


@dataclass(frozen=True)
class VehicleSnapshot:
    vehicle_id: str
    vehicle_type: str
    zone_id: str
    status: str


class VehicleNotAvailable(Exception):
    """availability rechazó la transición (409) o el vehículo no existe (404)."""

    def __init__(
        self,
        vehicle_id: str,
        reason: str,
        status: str | None = None,
        zone_id: str | None = None,
        vehicle_type: str | None = None,
    ) -> None:
        super().__init__(f"Vehículo {vehicle_id} no disponible: {reason}")
        self.vehicle_id = vehicle_id
        self.reason = reason
        self.status = status
        self.zone_id = zone_id
        self.vehicle_type = vehicle_type


class AvailabilityClient:
    """Contrato:

    POST /vehicles/{id}/hold        body {reservation_id, user_id}
    POST /vehicles/{id}/start-use   body {ride_id, user_id, reservation_id?}
    POST /vehicles/{id}/transition  body {to, reason, related_id, zone_id?}
      200 -> {vehicle_id, vehicle_type, zone_id, status}
    GET  /availability?zone_id=&type=
      200 -> [{vehicle_id, vehicle_type, zone_id, status, updated_at}]
      404 -> vehículo desconocido
      409 -> {"detail": {"message", "status", "zone_id", "vehicle_type"}}
    Ambas operaciones son idempotentes respecto a reservation_id / ride_id.
    """

    def __init__(self, client: ServiceClient) -> None:
        self.client = client

    @classmethod
    def from_env(cls, caller: str) -> "AvailabilityClient":
        url = os.environ.get("AVAILABILITY_URL", "http://availability:8000")
        return cls(ServiceClient("availability", url, caller))

    def hold(self, vehicle_id: str, reservation_id: str, user_id: str) -> VehicleSnapshot:
        response = self.client.post(
            f"/vehicles/{vehicle_id}/hold",
            json={"reservation_id": reservation_id, "user_id": user_id},
        )
        return self._parse(vehicle_id, response)

    def start_use(
        self, vehicle_id: str, ride_id: str, user_id: str, reservation_id: str | None = None
    ) -> VehicleSnapshot:
        body: dict[str, Any] = {"ride_id": ride_id, "user_id": user_id}
        if reservation_id:
            body["reservation_id"] = reservation_id
        response = self.client.post(f"/vehicles/{vehicle_id}/start-use", json=body)
        return self._parse(vehicle_id, response)

    def transition(
        self,
        vehicle_id: str,
        to: str,
        reason: str,
        related_id: str,
        zone_id: str | None = None,
    ) -> VehicleSnapshot:
        """Transiciones de mantenimiento/recolocación (T9–T14). Idempotente por `related_id`."""
        body: dict[str, Any] = {"to": to, "reason": reason, "related_id": related_id}
        if zone_id:
            body["zone_id"] = zone_id
        response = self.client.post(f"/vehicles/{vehicle_id}/transition", json=body)
        return self._parse(vehicle_id, response)

    def list_available(
        self, zone_id: str, vehicle_type: str | None = None
    ) -> list[VehicleSnapshot]:
        """Vehículos `AVAILABLE` en una zona (y del tipo indicado), ordenados por id."""
        params = {"zone_id": zone_id}
        if vehicle_type:
            params["type"] = vehicle_type
        response = self.client.get("/availability", params=params)
        if response.status_code != 200:
            raise RuntimeError(f"Respuesta inesperada de availability: {response.status_code}")
        return [
            VehicleSnapshot(
                vehicle_id=v["vehicle_id"],
                vehicle_type=v["vehicle_type"],
                zone_id=v["zone_id"],
                status=v["status"],
            )
            for v in response.json()
        ]

    @staticmethod
    def _parse(vehicle_id: str, response: httpx.Response) -> VehicleSnapshot:
        if response.status_code == 200:
            data = response.json()
            return VehicleSnapshot(
                vehicle_id=data["vehicle_id"],
                vehicle_type=data["vehicle_type"],
                zone_id=data["zone_id"],
                status=data["status"],
            )
        if response.status_code == 404:
            raise VehicleNotAvailable(vehicle_id, "NOT_FOUND")
        if response.status_code == 409:
            detail = response.json().get("detail", {})
            if not isinstance(detail, dict):
                detail = {"message": str(detail)}
            raise VehicleNotAvailable(
                vehicle_id,
                detail.get("message", "CONFLICT"),
                status=detail.get("status"),
                zone_id=detail.get("zone_id"),
                vehicle_type=detail.get("vehicle_type"),
            )
        raise RuntimeError(f"Respuesta inesperada de availability: {response.status_code}")


class ZonesClient:
    """GET /zones/{zone_id} -> 200 zona | 404."""

    def __init__(self, client: ServiceClient) -> None:
        self.client = client

    @classmethod
    def from_env(cls, caller: str) -> "ZonesClient":
        url = os.environ.get("ZONES_URL", "http://zones:8000")
        # Solo 1 reintento: el llamante degrada si zones no responde.
        return cls(ServiceClient("zones", url, caller, retries=1))

    def get_zone(self, zone_id: str) -> dict[str, Any] | None:
        response = self.client.get(f"/zones/{zone_id}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()
