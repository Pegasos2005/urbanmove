import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from profiles.main import ProfileRepository, app, get_repository, make_handlers
from urbanmove_common.auth import Role
from urbanmove_common.events import build_event
from urbanmove_common.testing import auth_header, create_table


@pytest.fixture
def ctx():
    with mock_aws():
        repo = ProfileRepository(create_table("profiles", "user_id"))
        app.dependency_overrides[get_repository] = lambda: repo
        yield TestClient(app), make_handlers(repo)["UserRegistered"]
        app.dependency_overrides.clear()


def _register(handler, user_id="u1"):
    event = build_event(
        "UserRegistered", "identity", {"user_id": user_id, "email": "a@b.c", "name": "Ana"}
    )
    handler(event)
    return event


def test_profile_created_from_event(ctx):
    client, handler = ctx
    _register(handler)
    resp = client.get("/profiles/u1", headers=auth_header("u1"))
    assert resp.status_code == 200
    assert resp.json()["name"] == "Ana"


def test_duplicate_event_is_idempotent(ctx):
    client, handler = ctx
    event = _register(handler)
    client.patch("/profiles/u1", json={"phone": "600000000"}, headers=auth_header("u1"))
    handler(event)  # reentrega del mismo evento
    assert client.get("/profiles/u1", headers=auth_header("u1")).json()["phone"] == "600000000"


def test_user_cannot_read_other_profile(ctx):
    client, handler = ctx
    _register(handler)
    assert client.get("/profiles/u1", headers=auth_header("u2")).status_code == 403


def test_maintenance_can_read_profiles(ctx):
    client, handler = ctx
    _register(handler)
    assert client.get("/profiles/u1", headers=auth_header("m", Role.MAINTENANCE)).status_code == 200


def test_update_and_logical_delete(ctx):
    client, handler = ctx
    _register(handler)
    resp = client.patch(
        "/profiles/u1", json={"preferred_vehicle_type": "SCOOTER"}, headers=auth_header("u1")
    )
    assert resp.json()["preferred_vehicle_type"] == "SCOOTER"
    assert client.delete("/profiles/u1", headers=auth_header("u1")).json()["active"] is False


def test_missing_profile_404(ctx):
    client, _ = ctx
    assert client.get("/profiles/nadie", headers=auth_header("nadie")).status_code == 404
