import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from zones.main import app, get_repository
from zones.repository import ZoneRepository

ZONE = {
    "zone_id": "triana",
    "name": "Triana",
    "center": {"lat": 28.1036, "lon": -15.4153},
    "radius_m": 400,
    "capacity": 20,
}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    with mock_aws():
        table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="zones-test",
            KeySchema=[{"AttributeName": "zone_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "zone_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        app.dependency_overrides[get_repository] = lambda: ZoneRepository(table)
        yield TestClient(app)
        app.dependency_overrides.clear()


def test_health(client):
    assert client.get("/health").json()["status"] == "ok"


def test_ready(client):
    assert client.get("/ready").status_code == 200


def test_create_and_get_zone(client):
    assert client.post("/zones", json=ZONE).status_code == 201
    body = client.get("/zones/triana").json()
    assert body["name"] == "Triana"
    assert body["center"]["lat"] == pytest.approx(28.1036)


def test_duplicate_zone_returns_409(client):
    client.post("/zones", json=ZONE)
    assert client.post("/zones", json=ZONE).status_code == 409


def test_unknown_zone_returns_404(client):
    assert client.get("/zones/no-existe").status_code == 404


def test_update_zone(client):
    client.post("/zones", json=ZONE)
    resp = client.patch("/zones/triana", json={"capacity": 5, "active": False})
    assert resp.status_code == 200
    assert resp.json()["capacity"] == 5
    assert [z["zone_id"] for z in client.get("/zones?only_active=true").json()] == []


def test_invalid_payload_returns_422(client):
    assert client.post("/zones", json={**ZONE, "radius_m": -1}).status_code == 422


def test_correlation_id_is_propagated(client):
    resp = client.get("/health", headers={"X-Correlation-ID": "abc-123"})
    assert resp.headers["X-Correlation-ID"] == "abc-123"
