import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from reservations.main import app, get_availability, get_publisher, get_repository, make_handlers
from reservations.repository import ReservationRepository
from urbanmove_common.auth import Role
from urbanmove_common.clients import VehicleNotAvailable, VehicleSnapshot
from urbanmove_common.events import build_event
from urbanmove_common.http import DependencyUnavailable
from urbanmove_common.testing import FakePublisher, auth_header, create_table


class FakeAvailability:
    """Imita el contrato de availability: hold atómico e idempotente por reservation_id."""

    def __init__(self) -> None:
        self.holds: dict[str, str] = {}  # vehicle_id -> reservation_id
        self.down = False

    def hold(self, vehicle_id, reservation_id, user_id):
        if self.down:
            raise DependencyUnavailable("availability", "timeout")
        if vehicle_id == "fantasma":
            raise VehicleNotAvailable(vehicle_id, "NOT_FOUND")
        holder = self.holds.get(vehicle_id)
        if holder and holder != reservation_id:
            raise VehicleNotAvailable(vehicle_id, "CONFLICT", "RESERVED", "triana", "BIKE")
        self.holds[vehicle_id] = reservation_id
        return VehicleSnapshot(vehicle_id, "BIKE", "triana", "RESERVED")


@pytest.fixture
def ctx(monkeypatch):
    monkeypatch.setenv("RESERVATION_TTL_SECONDS", "600")
    with mock_aws():
        table = create_table(
            "reservations", "reservation_id", gsis=[("user-index", "user_id", "created_at")]
        )
        repo = ReservationRepository(table)
        publisher = FakePublisher()
        availability = FakeAvailability()
        app.dependency_overrides[get_repository] = lambda: repo
        app.dependency_overrides[get_publisher] = lambda: publisher
        app.dependency_overrides[get_availability] = lambda: availability
        yield TestClient(app), repo, publisher, availability
        app.dependency_overrides.clear()


def _reserve(client, user="u1", vehicle="bike-1"):
    return client.post("/reservations", json={"vehicle_id": vehicle}, headers=auth_header(user))


def test_create_reservation(ctx):
    client, _, publisher, _ = ctx
    resp = _reserve(client)
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "PENDING"
    assert body["zone_id"] == "triana"
    event = publisher.last("VehicleReserved")
    assert event["data"]["reservation_id"] == body["reservation_id"]
    assert event["data"]["expires_at"] == body["expires_at"]


def test_same_vehicle_cannot_be_reserved_twice(ctx):
    client, _, publisher, _ = ctx
    assert _reserve(client, "u1").status_code == 201
    resp = _reserve(client, "u2")
    assert resp.status_code == 409
    rejected = publisher.last("ReservationRejected")
    assert rejected["data"]["zone_id"] == "triana"  # señal de demanda insatisfecha


def test_one_active_reservation_per_user(ctx):
    client, *_ = ctx
    assert _reserve(client, "u1", "bike-1").status_code == 201
    assert _reserve(client, "u1", "bike-2").status_code == 409


def test_unknown_vehicle_is_404(ctx):
    client, *_ = ctx
    assert _reserve(client, vehicle="fantasma").status_code == 404


def test_availability_down_returns_503_and_releases_user_lock(ctx):
    client, _, _, availability = ctx
    availability.down = True
    assert _reserve(client).status_code == 503
    availability.down = False
    assert _reserve(client).status_code == 201


def test_confirm_and_cancel(ctx):
    client, _, publisher, _ = ctx
    rid = _reserve(client).json()["reservation_id"]
    confirm = client.post(f"/reservations/{rid}/confirm", headers=auth_header("u1"))
    assert confirm.json()["status"] == "CONFIRMED"
    cancel = client.post(f"/reservations/{rid}/cancel", headers=auth_header("u1"))
    assert cancel.json()["status"] == "CANCELLED"
    assert publisher.types()[-2:] == ["ReservationConfirmed", "ReservationCancelled"]
    # Cancelar libera el bloqueo: el usuario puede volver a reservar.
    assert _reserve(client, "u1", "bike-2").status_code == 201


def test_cannot_cancel_twice(ctx):
    client, *_ = ctx
    rid = _reserve(client).json()["reservation_id"]
    client.post(f"/reservations/{rid}/cancel", headers=auth_header("u1"))
    assert client.post(f"/reservations/{rid}/cancel", headers=auth_header("u1")).status_code == 409


def test_other_user_cannot_touch_reservation(ctx):
    client, *_ = ctx
    rid = _reserve(client).json()["reservation_id"]
    assert client.post(f"/reservations/{rid}/cancel", headers=auth_header("u2")).status_code == 403


def test_expire_is_noop_before_deadline(ctx):
    client, *_ = ctx
    rid = _reserve(client).json()["reservation_id"]
    resp = client.post(f"/reservations/{rid}/expire", headers=auth_header("lambda", Role.SERVICE))
    assert resp.json() == {"reservation_id": rid, "expired": False, "status": "PENDING"}


def test_expire_after_deadline_is_idempotent(ctx, monkeypatch):
    client, _, publisher, _ = ctx
    monkeypatch.setenv("RESERVATION_TTL_SECONDS", "0")
    rid = _reserve(client).json()["reservation_id"]
    service = auth_header("lambda", Role.SERVICE)
    assert client.post(f"/reservations/{rid}/expire", headers=service).json()["expired"] is True
    again = client.post(f"/reservations/{rid}/expire", headers=service).json()
    assert again == {"reservation_id": rid, "expired": False, "status": "EXPIRED"}
    assert publisher.types().count("ReservationExpired") == 1
    # Confirmar una reserva caducada no es posible.
    assert client.post(f"/reservations/{rid}/confirm", headers=auth_header("u1")).status_code == 409


def test_expire_requires_service_role(ctx):
    client, *_ = ctx
    rid = _reserve(client).json()["reservation_id"]
    assert client.post(f"/reservations/{rid}/expire", headers=auth_header("u1")).status_code == 403


def test_ride_started_consumes_reservation(ctx):
    client, repo, *_ = ctx
    rid = _reserve(client).json()["reservation_id"]
    handler = make_handlers(repo)["RideStarted"]
    event = build_event("RideStarted", "rides", {"ride_id": "r1", "reservation_id": rid})
    handler(event)
    handler(event)  # duplicado: no-op
    assert repo.get(rid)["status"] == "CONSUMED"
    assert _reserve(client, "u1", "bike-2").status_code == 201


def test_list_own_reservations(ctx):
    client, *_ = ctx
    rid = _reserve(client).json()["reservation_id"]
    client.post(f"/reservations/{rid}/cancel", headers=auth_header("u1"))
    _reserve(client, "u1", "bike-2")
    resp = client.get("/reservations?user_id=u1", headers=auth_header("u1"))
    assert [r["status"] for r in resp.json()] == ["PENDING", "CANCELLED"]
    assert client.get("/reservations?user_id=u1", headers=auth_header("u2")).status_code == 403
