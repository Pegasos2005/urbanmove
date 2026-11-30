"""Cliente HTTP de la app de usuarios.

Encapsula las llamadas a las APIs públicas de UrbanMove para que la interfaz (Streamlit) no
trate con HTTP. Cada acción usa un `X-Correlation-ID` nuevo, que se guarda en
`last_correlation_id` para mostrarlo en pantalla y poder seguir el flujo en logs e historial.
"""

import os
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

ACTIVE_RESERVATION = ("PENDING", "CONFIRMED")


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default).rstrip("/")


@dataclass
class ServiceUrls:
    identity: str = field(default_factory=lambda: _env("IDENTITY_URL", "http://localhost:8002"))
    profiles: str = field(default_factory=lambda: _env("PROFILES_URL", "http://localhost:8003"))
    zones: str = field(default_factory=lambda: _env("ZONES_URL", "http://localhost:8001"))
    availability: str = field(
        default_factory=lambda: _env("AVAILABILITY_URL", "http://localhost:8008")
    )
    reservations: str = field(
        default_factory=lambda: _env("RESERVATIONS_URL", "http://localhost:8004")
    )
    rides: str = field(default_factory=lambda: _env("RIDES_URL", "http://localhost:8005"))
    history: str = field(default_factory=lambda: _env("HISTORY_URL", "http://localhost:8006"))


class ApiError(Exception):
    """Error devuelto por un servicio (o servicio inaccesible, status 503)."""

    def __init__(self, status: int, detail: str, service: str) -> None:
        super().__init__(f"[{service}] {status}: {detail}")
        self.status = status
        self.detail = detail
        self.service = service


def _format_detail(body: Any) -> str:
    """Convierte el `detail` de FastAPI (texto, dict o lista de errores 422) en un mensaje legible."""
    detail = body.get("detail", body) if isinstance(body, dict) else body
    if isinstance(detail, list):
        parts = []
        for error in detail:
            location = ".".join(str(p) for p in error.get("loc", [])[1:])
            parts.append(f"{location}: {error.get('msg')}" if location else str(error.get("msg")))
        return "; ".join(parts)
    if isinstance(detail, dict):
        return " | ".join(f"{k}={v}" for k, v in detail.items() if v is not None)
    return str(detail)


def seconds_until(iso_timestamp: str, now: datetime | None = None) -> int:
    """Segundos que faltan hasta una fecha ISO (negativo si ya pasó)."""
    moment = datetime.fromisoformat(iso_timestamp)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return int((moment - (now or datetime.now(UTC))).total_seconds())


class UrbanMoveAPI:
    def __init__(
        self,
        urls: ServiceUrls | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout: float = 5.0,
    ) -> None:
        self.urls = urls or ServiceUrls()
        self._http = httpx.Client(timeout=timeout, transport=transport)
        self.token: str | None = None
        self.user: dict[str, Any] | None = None
        self.last_correlation_id: str | None = None

    # ------------------------------------------------------------------ infraestructura

    @property
    def logged_in(self) -> bool:
        return self.token is not None

    @property
    def user_id(self) -> str:
        if not self.user:
            raise ApiError(401, "No has iniciado sesión", "app")
        return self.user["user_id"]

    def _request(
        self, service: str, method: str, path: str, *, auth: bool = True, **kwargs: Any
    ) -> Any:
        self.last_correlation_id = str(uuid.uuid4())
        headers = {"X-Correlation-ID": self.last_correlation_id}
        if auth and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        url = getattr(self.urls, service) + path
        try:
            response = self._http.request(method, url, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise ApiError(503, "El servicio no responde", service) from exc
        if response.status_code >= 400:
            try:
                detail = _format_detail(response.json())
            except ValueError:
                detail = response.text or response.reason_phrase
            raise ApiError(response.status_code, detail, service)
        return response.json() if response.content else None

    # ------------------------------------------------------------------ identidad

    def register(self, email: str, name: str, password: str) -> dict[str, Any]:
        """Registra al usuario e inicia sesión."""
        self._request(
            "identity",
            "POST",
            "/auth/register",
            auth=False,
            json={"email": email, "name": name, "password": password},
        )
        return self.login(email, password)

    def login(self, email: str, password: str) -> dict[str, Any]:
        body = self._request(
            "identity",
            "POST",
            "/auth/login",
            auth=False,
            json={"email": email, "password": password},
        )
        self.token = body["access_token"]
        self.user = body["user"]
        return self.user

    def logout(self) -> None:
        self.token = None
        self.user = None

    # ------------------------------------------------------------------ perfil y zonas

    def profile(self) -> dict[str, Any]:
        return self._request("profiles", "GET", f"/profiles/{self.user_id}")

    def update_profile(self, **changes: Any) -> dict[str, Any]:
        changes = {k: v for k, v in changes.items() if v not in (None, "")}
        return self._request("profiles", "PATCH", f"/profiles/{self.user_id}", json=changes)

    def zones(self) -> list[dict[str, Any]]:
        return self._request("zones", "GET", "/zones", auth=False, params={"only_active": True})

    def available(self, zone_id: str, vehicle_type: str | None = None) -> list[dict[str, Any]]:
        params = {"zone_id": zone_id}
        if vehicle_type:
            params["type"] = vehicle_type
        return self._request("availability", "GET", "/availability", params=params)

    def vehicle_status(self, vehicle_id: str) -> dict[str, Any]:
        return self._request("availability", "GET", f"/vehicles/{vehicle_id}/status")

    # ------------------------------------------------------------------ reservas

    def reservations(self, status: str | None = None) -> list[dict[str, Any]]:
        params = {"user_id": self.user_id}
        if status:
            params["status"] = status
        return self._request("reservations", "GET", "/reservations", params=params)

    def active_reservation(self) -> dict[str, Any] | None:
        return next((r for r in self.reservations() if r["status"] in ACTIVE_RESERVATION), None)

    def reserve(self, vehicle_id: str) -> dict[str, Any]:
        return self._request(
            "reservations", "POST", "/reservations", json={"vehicle_id": vehicle_id}
        )

    def confirm(self, reservation_id: str) -> dict[str, Any]:
        return self._request("reservations", "POST", f"/reservations/{reservation_id}/confirm")

    def cancel(self, reservation_id: str) -> dict[str, Any]:
        return self._request("reservations", "POST", f"/reservations/{reservation_id}/cancel")

    # ------------------------------------------------------------------ viajes

    def rides(self, status: str | None = None) -> list[dict[str, Any]]:
        params = {"user_id": self.user_id}
        if status:
            params["status"] = status
        return self._request("rides", "GET", "/rides", params=params)

    def active_ride(self) -> dict[str, Any] | None:
        rides = self.rides(status="IN_PROGRESS")
        return rides[0] if rides else None

    def start_ride(self, vehicle_id: str, reservation_id: str | None = None) -> dict[str, Any]:
        body = {"vehicle_id": vehicle_id, "reservation_id": reservation_id}
        return self._request("rides", "POST", "/rides", json=body)

    def finish_ride(
        self, ride_id: str, destination_zone_id: str, distance_km: float | None = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"destination_zone_id": destination_zone_id}
        if distance_km:
            body["distance_km"] = distance_km
        return self._request("rides", "POST", f"/rides/{ride_id}/finish", json=body)

    # ------------------------------------------------------------------ historial

    def history(self, limit: int = 50) -> list[dict[str, Any]]:
        return self._request(
            "history", "GET", f"/history/users/{self.user_id}", params={"limit": limit}
        )
