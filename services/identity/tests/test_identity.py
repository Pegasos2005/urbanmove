import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from identity.main import app, get_publisher, get_repository
from identity.repository import IdentityRepository
from urbanmove_common.auth import Role, decode_token
from urbanmove_common.testing import FakePublisher, auth_header, create_table

USER = {"email": "Ana@Example.com", "name": "Ana", "password": "secreto123"}


@pytest.fixture
def ctx():
    with mock_aws():
        repo = IdentityRepository(create_table("identity", "pk"))
        publisher = FakePublisher()
        app.dependency_overrides[get_repository] = lambda: repo
        app.dependency_overrides[get_publisher] = lambda: publisher
        yield TestClient(app), publisher
        app.dependency_overrides.clear()


def test_register_publishes_user_registered(ctx):
    client, publisher = ctx
    resp = client.post("/auth/register", json=USER)
    assert resp.status_code == 201
    body = resp.json()
    assert body["role"] == "USER"
    assert body["email"] == "ana@example.com"
    event = publisher.last("UserRegistered")
    assert event["data"]["user_id"] == body["user_id"]
    assert event["source"] == "urbanmove.identity"


def test_duplicate_email_is_409_case_insensitive(ctx):
    client, _ = ctx
    client.post("/auth/register", json=USER)
    assert (
        client.post("/auth/register", json={**USER, "email": "ana@example.com"}).status_code == 409
    )


def test_login_and_me(ctx):
    client, _ = ctx
    user_id = client.post("/auth/register", json=USER).json()["user_id"]
    resp = client.post("/auth/login", json={"email": USER["email"], "password": USER["password"]})
    assert resp.status_code == 200
    token = resp.json()["access_token"]
    assert decode_token(token).subject == user_id
    me = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.json()["name"] == "Ana"


def test_login_wrong_password(ctx):
    client, _ = ctx
    client.post("/auth/register", json=USER)
    resp = client.post("/auth/login", json={"email": USER["email"], "password": "incorrecta"})
    assert resp.status_code == 401


def test_short_password_rejected(ctx):
    client, _ = ctx
    assert client.post("/auth/register", json={**USER, "password": "123"}).status_code == 422


def test_staff_requires_admin(ctx):
    client, _ = ctx
    staff = {**USER, "email": "tec@urbanmove.es", "role": "MAINTENANCE"}
    assert client.post("/auth/staff", json=staff, headers=auth_header("u1")).status_code == 403
    resp = client.post("/auth/staff", json=staff, headers=auth_header("admin", Role.ADMIN))
    assert resp.status_code == 201
    assert resp.json()["role"] == "MAINTENANCE"


def test_register_succeeds_even_if_publish_fails(ctx):
    client, _ = ctx

    class Broken:
        def publish(self, event):
            raise RuntimeError("EventBridge caído")

    app.dependency_overrides[get_publisher] = lambda: Broken()
    assert client.post("/auth/register", json=USER).status_code == 201
