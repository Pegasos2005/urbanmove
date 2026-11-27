import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from history.main import HistoryRepository, app, get_repository, make_handlers
from urbanmove_common.auth import Role
from urbanmove_common.events import build_event
from urbanmove_common.testing import auth_header, create_table


@pytest.fixture
def ctx():
    with mock_aws():
        repo = HistoryRepository(
            create_table(
                "history", "entity_key", "sk", gsis=[("correlation-index", "correlation_id", "sk")]
            )
        )
        app.dependency_overrides[get_repository] = lambda: repo
        yield TestClient(app), make_handlers(repo), repo
        app.dependency_overrides.clear()


def _flow(handlers):
    corr = "flujo-1"
    events = [
        build_event(
            "VehicleReserved",
            "reservations",
            {"reservation_id": "r1", "user_id": "u1", "vehicle_id": "bike-1"},
            correlation_id=corr,
        ),
        build_event(
            "RideStarted",
            "rides",
            {"ride_id": "ride1", "user_id": "u1", "vehicle_id": "bike-1"},
            correlation_id=corr,
        ),
        build_event(
            "RideFinished",
            "rides",
            {"ride_id": "ride1", "user_id": "u1", "vehicle_id": "bike-1", "cost_eur": 0.6},
            correlation_id=corr,
        ),
    ]
    for event in events:
        handlers[event["event_type"]](event)
    return events


def test_user_timeline_newest_first(ctx):
    client, handlers, _ = ctx
    _flow(handlers)
    resp = client.get("/history/users/u1", headers=auth_header("u1"))
    assert [e["event_type"] for e in resp.json()] == [
        "RideFinished",
        "RideStarted",
        "VehicleReserved",
    ]
    assert resp.json()[0]["data"]["cost_eur"] == 0.6


def test_filter_by_type(ctx):
    client, handlers, _ = ctx
    _flow(handlers)
    resp = client.get("/history/users/u1?type=RideStarted", headers=auth_header("u1"))
    assert len(resp.json()) == 1


def test_vehicle_timeline_requires_maintenance(ctx):
    client, handlers, _ = ctx
    _flow(handlers)
    assert client.get("/history/vehicles/bike-1", headers=auth_header("u1")).status_code == 403
    resp = client.get("/history/vehicles/bike-1", headers=auth_header("m", Role.MAINTENANCE))
    assert len(resp.json()) == 3


def test_duplicate_events_are_recorded_once(ctx):
    client, handlers, repo = ctx
    events = _flow(handlers)
    assert repo.record(events[0]) == 0
    assert len(client.get("/history/users/u1", headers=auth_header("u1")).json()) == 3


def test_correlation_view(ctx):
    client, handlers, _ = ctx
    _flow(handlers)
    resp = client.get("/history/correlation/flujo-1", headers=auth_header("a", Role.ADMIN))
    assert [e["event_type"] for e in resp.json()] == [
        "VehicleReserved",
        "RideStarted",
        "RideFinished",
    ]


def test_users_cannot_read_others_history(ctx):
    client, handlers, _ = ctx
    _flow(handlers)
    assert client.get("/history/users/u1", headers=auth_header("u2")).status_code == 403
