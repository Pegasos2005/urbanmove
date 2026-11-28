import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from urbanmove_common.auth import Role
from urbanmove_common.testing import auth_header
from zones.main import app, get_repository
from zones.repository import ZoneRepository

ADMIN = auth_header("admin", Role.ADMIN)

ZONE = {
    "zone_id": "triana",
    "name": "Triana",
    "center": {"lat": 28.1036, "lon": -15.4153},
    "radius_m": 400,
    "capacity": 20,
}


@pytest.fixture
def client():
    with mock_aws():
        table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="urbanmove-zones",
            KeySchema=[{"AttributeName": "zone_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "zone_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        get_repository.cache_clear()  # /ready usa el repositorio real (tabla urbanmove-zones)
        app.dependency_overrides[get_repository] = lambda: ZoneRepository(table)
        yield TestClient(app)
        app.dependency_overrides.clear()
        get_repository.cache_clear()


def test_health(client):
    assert client.get("/health").json()["status"] == "ok"


def test_ready(client):
    assert client.get("/ready").status_code == 200


def test_create_and_get_zone(client):
    assert client.post("/zones", json=ZONE, headers=ADMIN).status_code == 201
    body = client.get("/zones/triana").json()
    assert body["name"] == "Triana"
    assert body["center"]["lat"] == pytest.approx(28.1036)


def test_duplicate_zone_returns_409(client):
    client.post("/zones", json=ZONE, headers=ADMIN)
    assert client.post("/zones", json=ZONE, headers=ADMIN).status_code == 409


def test_unknown_zone_returns_404(client):
    assert client.get("/zones/no-existe").status_code == 404


def test_update_zone(client):
    client.post("/zones", json=ZONE, headers=ADMIN)
    resp = client.patch("/zones/triana", json={"capacity": 5, "active": False}, headers=ADMIN)
    assert resp.status_code == 200
    assert resp.json()["capacity"] == 5
    assert [z["zone_id"] for z in client.get("/zones?only_active=true").json()] == []


def test_invalid_payload_returns_422(client):
    assert client.post("/zones", json={**ZONE, "radius_m": -1}, headers=ADMIN).status_code == 422


def test_correlation_id_is_propagated(client):
    resp = client.get("/health", headers={"X-Correlation-ID": "abc-123"})
    assert resp.headers["X-Correlation-ID"] == "abc-123"


def test_create_requires_admin(client):
    assert client.post("/zones", json=ZONE).status_code == 401
    assert client.post("/zones", json=ZONE, headers=auth_header("u1")).status_code == 403
