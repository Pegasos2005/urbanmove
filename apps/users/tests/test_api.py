import json
from datetime import UTC, datetime

import httpx
import pytest

from users_app.api import ApiError, ServiceUrls, UrbanMoveAPI, _format_detail, seconds_until

URLS = ServiceUrls(
    identity="http://identity",
    profiles="http://profiles",
    zones="http://zones",
    availability="http://availability",
    reservations="http://reservations",
    rides="http://rides",
    history="http://history",
)


def make_api(handler) -> UrbanMoveAPI:
    return UrbanMoveAPI(urls=URLS, transport=httpx.MockTransport(handler))


def login_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/auth/login":
        user = {"user_id": "u1", "email": "ana@urbanmove.es", "name": "Ana", "role": "USER"}
        return httpx.Response(200, json={"access_token": "tok", "user": user, "expires_in": 3600})
    if request.url.path == "/auth/register":
        return httpx.Response(201, json={"user_id": "u1"})
    raise AssertionError(f"ruta inesperada {request.url}")


def test_register_logs_in_and_keeps_token():
    api = make_api(login_handler)
    user = api.register("ana@urbanmove.es", "Ana", "secreto123")
    assert user["user_id"] == "u1"
    assert api.logged_in and api.token == "tok"


def test_requests_carry_token_and_new_correlation_id():
    seen = []

    def handler(request):
        if request.url.path == "/auth/login":
            return login_handler(request)
        seen.append(request)
        return httpx.Response(200, json=[])

    api = make_api(handler)
    api.login("ana@urbanmove.es", "x")
    first_cid = api.last_correlation_id
    api.available("triana", "BIKE")
    request = seen[0]
    assert request.url.host == "availability"
    assert request.url.params["zone_id"] == "triana"
    assert request.url.params["type"] == "BIKE"
    assert request.headers["authorization"] == "Bearer tok"
    assert request.headers["x-correlation-id"] == api.last_correlation_id != first_cid


def test_reserve_conflict_becomes_api_error():
    def handler(request):
        if request.url.path.startswith("/auth"):
            return login_handler(request)
        return httpx.Response(409, json={"detail": "Vehículo no disponible (RESERVED)"})

    api = make_api(handler)
    api.login("ana@urbanmove.es", "x")
    with pytest.raises(ApiError) as exc:
        api.reserve("bike-001")
    assert exc.value.status == 409
    assert exc.value.service == "reservations"
    assert "RESERVED" in exc.value.detail


def test_unreachable_service_becomes_503():
    def handler(request):
        if request.url.path.startswith("/auth"):
            return login_handler(request)
        raise httpx.ConnectError("caído")

    api = make_api(handler)
    api.login("ana@urbanmove.es", "x")
    with pytest.raises(ApiError) as exc:
        api.history()
    assert exc.value.status == 503
    assert exc.value.service == "history"


def test_active_reservation_and_ride():
    def handler(request):
        if request.url.path.startswith("/auth"):
            return login_handler(request)
        if request.url.path == "/reservations":
            assert request.url.params["user_id"] == "u1"
            return httpx.Response(
                200,
                json=[
                    {"reservation_id": "r2", "status": "CONFIRMED"},
                    {"reservation_id": "r1", "status": "CANCELLED"},
                ],
            )
        if request.url.path == "/rides":
            assert request.url.params["status"] == "IN_PROGRESS"
            return httpx.Response(200, json=[])
        raise AssertionError(request.url)

    api = make_api(handler)
    api.login("ana@urbanmove.es", "x")
    assert api.active_reservation()["reservation_id"] == "r2"
    assert api.active_ride() is None


def test_finish_ride_sends_distance_only_when_given():
    bodies = []

    def handler(request):
        if request.url.path.startswith("/auth"):
            return login_handler(request)
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"ride_id": "x"})

    api = make_api(handler)
    api.login("ana@urbanmove.es", "x")
    api.finish_ride("x", "vegueta")
    api.finish_ride("x", "vegueta", 2.5)
    assert bodies == [
        {"destination_zone_id": "vegueta"},
        {"destination_zone_id": "vegueta", "distance_km": 2.5},
    ]


def test_user_id_requires_login():
    with pytest.raises(ApiError) as exc:
        make_api(login_handler).reservations()
    assert exc.value.status == 401


def test_format_detail_variants():
    assert _format_detail({"detail": "texto"}) == "texto"
    validation = {"detail": [{"loc": ["body", "password"], "msg": "too short"}]}
    assert _format_detail(validation) == "password: too short"
    assert _format_detail({"detail": {"message": "X", "status": "RESERVED", "zone_id": None}}) == (
        "message=X | status=RESERVED"
    )


def test_seconds_until():
    now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    assert seconds_until("2026-12-01T10:05:00+00:00", now) == 300
    assert seconds_until("2026-12-01T09:59:00+00:00", now) == -60
