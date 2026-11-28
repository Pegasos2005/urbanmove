import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from inventory.main import app, get_publisher, get_repository, get_zones
from inventory.repository import InventoryRepository
from urbanmove_common.auth import Role
from urbanmove_common.http import DependencyUnavailable
from urbanmove_common.testing import FakePublisher, auth_header, create_table

STAFF = auth_header("tec-1", Role.MAINTENANCE)
ADMIN = auth_header("admin-1", Role.ADMIN)


class FakeZones:
    def __init__(self) -> None:
        self.down = False

    def get_zone(self, zone_id):
        if self.down:
            raise DependencyUnavailable("zones", "timeout")
        return {"zone_id": zone_id} if zone_id in {"triana", "vegueta"} else None


@pytest.fixture
def ctx():
    with mock_aws():
        repo = InventoryRepository(create_table("inventory", "vehicle_id"))
        publisher = FakePublisher()
        zones = FakeZones()
        app.dependency_overrides[get_repository] = lambda: repo
        app.dependency_overrides[get_publisher] = lambda: publisher
        app.dependency_overrides[get_zones] = lambda: zones
        yield TestClient(app), repo, publisher, zones
        app.dependency_overrides.clear()


def _body(**overrides):
    body = {
        "type": "BIKE",
        "model": "Orbea Urban E",
        "purchase_date": "2026-11-01",
        "price_eur": 1299.9,
        "initial_zone_id": "triana",
    }
    body.update(overrides)
    return body


def test_register_vehicle_generates_id_and_publishes(ctx):
    client, _, publisher, _ = ctx
    resp = client.post("/inventory/vehicles", json=_body(), headers=STAFF)
    assert resp.status_code == 201
    body = resp.json()
    assert body["vehicle_id"].startswith("bike-")
    assert body["status"] == "ACTIVE"
    event = publisher.last("VehiclePurchased")
    assert event["data"] == {
        "vehicle_id": body["vehicle_id"],
        "type": "BIKE",
        "model": "Orbea Urban E",
        "purchase_date": "2026-11-01",
        "price_eur": 1299.9,
        "initial_zone_id": "triana",
    }
    assert event["source"] == "urbanmove.inventory"


def test_register_with_explicit_id_and_duplicate_is_409(ctx):
    client, _, publisher, _ = ctx
    body = _body(type="SCOOTER", vehicle_id="scooter-001")
    assert client.post("/inventory/vehicles", json=body, headers=STAFF).status_code == 201
    assert client.post("/inventory/vehicles", json=body, headers=STAFF).status_code == 409
    assert publisher.types() == ["VehiclePurchased"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"type": "CAR"},
        {"price_eur": -1},
        {"purchase_date": "ayer"},
        {"model": ""},
        {"vehicle_id": "Bike 1"},
    ],
)
def test_validation_errors(ctx, overrides):
    client, *_ = ctx
    assert (
        client.post("/inventory/vehicles", json=_body(**overrides), headers=STAFF).status_code
        == 422
    )


def test_unknown_zone_is_422(ctx):
    client, _, publisher, _ = ctx
    resp = client.post("/inventory/vehicles", json=_body(initial_zone_id="marte"), headers=STAFF)
    assert resp.status_code == 422
    assert publisher.events == []


def test_zones_down_accepts_vehicle(ctx):
    client, _, _, zones = ctx
    zones.down = True
    assert client.post("/inventory/vehicles", json=_body(), headers=STAFF).status_code == 201


def test_permissions(ctx):
    client, *_ = ctx
    user = auth_header("u1")
    assert client.post("/inventory/vehicles", json=_body()).status_code == 401
    assert client.post("/inventory/vehicles", json=_body(), headers=user).status_code == 403
    assert client.get("/inventory/vehicles", headers=user).status_code == 403
    # Retirar es solo de ADMIN.
    client.post("/inventory/vehicles", json=_body(vehicle_id="bike-1"), headers=STAFF)
    assert client.post("/inventory/vehicles/bike-1/retire", headers=STAFF).status_code == 403


def test_list_and_filter_by_type(ctx):
    client, *_ = ctx
    client.post("/inventory/vehicles", json=_body(vehicle_id="bike-1"), headers=STAFF)
    client.post(
        "/inventory/vehicles", json=_body(type="SCOOTER", vehicle_id="scooter-1"), headers=STAFF
    )
    all_ids = [v["vehicle_id"] for v in client.get("/inventory/vehicles", headers=STAFF).json()]
    assert all_ids == ["bike-1", "scooter-1"]
    scooters = client.get("/inventory/vehicles?type=SCOOTER", headers=STAFF).json()
    assert [v["vehicle_id"] for v in scooters] == ["scooter-1"]
    assert (
        client.get("/inventory/vehicles/bike-1", headers=STAFF).json()["model"] == "Orbea Urban E"
    )
    assert client.get("/inventory/vehicles/nada", headers=STAFF).status_code == 404


def test_retire_once(ctx):
    client, _, publisher, _ = ctx
    client.post("/inventory/vehicles", json=_body(vehicle_id="bike-1"), headers=STAFF)
    resp = client.post(
        "/inventory/vehicles/bike-1/retire", json={"reason": "VANDALISM"}, headers=ADMIN
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "RETIRED"
    assert publisher.last("VehicleRetired")["data"] == {
        "vehicle_id": "bike-1",
        "reason": "VANDALISM",
    }
    # Retirar dos veces es un conflicto y no repite el evento.
    assert client.post("/inventory/vehicles/bike-1/retire", headers=ADMIN).status_code == 409
    assert publisher.types().count("VehicleRetired") == 1


def test_retire_unknown_is_404(ctx):
    client, *_ = ctx
    assert client.post("/inventory/vehicles/nada/retire", headers=ADMIN).status_code == 404
