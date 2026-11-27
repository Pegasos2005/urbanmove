from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from rides.main import app, get_availability, get_publisher, get_repository, get_zones
from rides.pricing import billable_minutes, ride_cost
from rides.repository import RideRepository
from urbanmove_common.auth import Role
from urbanmove_common.clients import VehicleNotAvailable, VehicleSnapshot
from urbanmove_common.http import DependencyUnavailable
from urbanmove_common.testing import FakePublisher, auth_header, create_table


class FakeAvailability:
    def __init__(self) -> None:
        self.in_use: dict[str, str] = {}
        self.down = False

    def start_use(self, vehicle_id, ride_id, user_id, reservation_id=None):
        if self.down:
            raise DependencyUnavailable("availability", "timeout")
        if self.in_use.get(vehicle_id, ride_id) != ride_id:
            raise VehicleNotAvailable(vehicle_id, "CONFLICT", "IN_USE")
        self.in_use[vehicle_id] = ride_id
        vtype = "SCOOTER" if vehicle_id.startswith("scooter") else "BIKE"
        return VehicleSnapshot(vehicle_id, vtype, "triana", "IN_USE")


class FakeZones:
    def __init__(self) -> None:
        self.down = False
        self.zones = {
            "vegueta": {"zone_id": "vegueta", "active": True, "parking_allowed": True},
            "prohibida": {"zone_id": "prohibida", "active": True, "parking_allowed": False},
        }

    def get_zone(self, zone_id):
        if self.down:
            raise DependencyUnavailable("zones", "timeout")
        return self.zones.get(zone_id)


@pytest.fixture
def ctx():
    with mock_aws():
        repo = RideRepository(
            create_table("rides", "ride_id", gsis=[("user-index", "user_id", "started_at")])
        )
        publisher, availability, zones = FakePublisher(), FakeAvailability(), FakeZones()
        app.dependency_overrides.update(
            {
                get_repository: lambda: repo,
                get_publisher: lambda: publisher,
                get_availability: lambda: availability,
                get_zones: lambda: zones,
            }
        )
        yield TestClient(app), publisher, availability, zones
        app.dependency_overrides.clear()


def _start(client, user="u1", vehicle="bike-1", reservation_id=None):
    body = {"vehicle_id": vehicle, "reservation_id": reservation_id}
    return client.post("/rides", json=body, headers=auth_header(user))


def _finish(client, ride_id, zone="vegueta", user="u1", **extra):
    return client.post(
        f"/rides/{ride_id}/finish",
        json={"destination_zone_id": zone, **extra},
        headers=auth_header(user),
    )


def test_pricing():
    assert billable_minutes(0, 1) == 1
    assert billable_minutes(0, 61) == 2
    assert ride_cost("BIKE", 10) == Decimal("1.50")
    assert ride_cost("SCOOTER", 10) == Decimal("2.50")


def test_start_and_finish_ride(ctx):
    client, publisher, *_ = ctx
    resp = _start(client, reservation_id="res-1")
    assert resp.status_code == 201
    ride = resp.json()
    assert ride["status"] == "IN_PROGRESS"
    assert ride["origin_zone_id"] == "triana"
    started = publisher.last("RideStarted")["data"]
    assert started["reservation_id"] == "res-1"

    finished = _finish(client, ride["ride_id"], distance_km=1.2).json()
    assert finished["status"] == "FINISHED"
    assert finished["duration_min"] == 1
    assert finished["cost_eur"] == 0.6
    assert finished["zone_validated"] is True
    event = publisher.last("RideFinished")["data"]
    assert event["destination_zone_id"] == "vegueta"
    assert event["cost_eur"] == 0.6


def test_one_ride_in_progress_per_user(ctx):
    client, *_ = ctx
    _start(client, vehicle="bike-1")
    assert _start(client, vehicle="bike-2").status_code == 409


def test_vehicle_in_use_by_other_user(ctx):
    client, *_ = ctx
    _start(client, "u1", "bike-1")
    assert _start(client, "u2", "bike-1").status_code == 409
    # El fallo libera el bloqueo de u2.
    assert _start(client, "u2", "bike-2").status_code == 201


def test_availability_down_returns_503(ctx):
    client, _, availability, _ = ctx
    availability.down = True
    assert _start(client).status_code == 503
    availability.down = False
    assert _start(client).status_code == 201


def test_finish_degrades_when_zones_down(ctx):
    client, publisher, _, zones = ctx
    ride_id = _start(client).json()["ride_id"]
    zones.down = True
    resp = _finish(client, ride_id)
    assert resp.status_code == 200
    assert resp.json()["zone_validated"] is False
    assert publisher.last("RideFinished")["data"]["zone_validated"] is False


def test_finish_rejects_invalid_zones(ctx):
    client, *_ = ctx
    ride_id = _start(client).json()["ride_id"]
    assert _finish(client, ride_id, zone="no-existe").status_code == 422
    assert _finish(client, ride_id, zone="prohibida").status_code == 422
    assert _finish(client, ride_id).status_code == 200


def test_cannot_finish_twice_or_others_ride(ctx):
    client, *_ = ctx
    ride_id = _start(client).json()["ride_id"]
    assert _finish(client, ride_id, user="u2").status_code == 403
    assert _finish(client, ride_id).status_code == 200
    assert _finish(client, ride_id).status_code == 409


def test_finishing_releases_lock_and_lists_history(ctx):
    client, *_ = ctx
    first = _start(client, vehicle="scooter-1").json()["ride_id"]
    _finish(client, first)
    assert _start(client, vehicle="bike-1").status_code == 201
    rides = client.get("/rides?user_id=u1", headers=auth_header("u1")).json()
    assert [r["status"] for r in rides] == ["IN_PROGRESS", "FINISHED"]
    assert rides[1]["vehicle_type"] == "SCOOTER"


def test_maintenance_can_read_rides(ctx):
    client, *_ = ctx
    ride_id = _start(client).json()["ride_id"]
    resp = client.get(f"/rides/{ride_id}", headers=auth_header("m", Role.MAINTENANCE))
    assert resp.status_code == 200
