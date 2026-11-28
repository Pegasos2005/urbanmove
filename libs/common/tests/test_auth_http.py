import httpx
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from urbanmove_common.auth import Principal, Role, create_token, decode_token, require_roles
from urbanmove_common.http import DependencyUnavailable, ServiceClient
from urbanmove_common.testing import auth_header


def test_token_roundtrip():
    principal = decode_token(create_token("u1", Role.MAINTENANCE, email="a@b.c"))
    assert principal == Principal("u1", Role.MAINTENANCE, "a@b.c")


@pytest.fixture
def protected_client():
    app = FastAPI()

    @app.get("/maint")
    def maint(p: Principal = Depends(require_roles(Role.MAINTENANCE))):
        return {"sub": p.subject}

    return TestClient(app)


def test_require_roles(protected_client):
    assert protected_client.get("/maint").status_code == 401
    assert protected_client.get("/maint", headers=auth_header("u1")).status_code == 403
    ok = protected_client.get("/maint", headers=auth_header("m1", Role.MAINTENANCE))
    assert ok.json() == {"sub": "m1"}
    assert protected_client.get("/maint", headers=auth_header("a", Role.ADMIN)).status_code == 200


def test_invalid_token_is_401(protected_client):
    headers = {"Authorization": "Bearer basura"}
    assert protected_client.get("/maint", headers=headers).status_code == 401


def _client(handler, retries=2):
    return ServiceClient(
        "remote", "http://remote", "tests", retries=retries, transport=httpx.MockTransport(handler)
    )


def test_client_propagates_headers_and_returns_4xx():
    seen = {}

    def handler(request: httpx.Request):
        seen.update(request.headers)
        return httpx.Response(409, json={"detail": "conflict"})

    response = _client(handler).post("/x", json={})
    assert response.status_code == 409
    assert "x-correlation-id" in seen
    assert decode_token(seen["authorization"].split()[1]).role == Role.SERVICE


def test_client_retries_then_raises_dependency_unavailable():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503)

    with pytest.raises(DependencyUnavailable):
        _client(handler, retries=1).get("/x")
    assert len(calls) == 2


def test_client_recovers_after_transient_error():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("caído")
        return httpx.Response(200, json={"ok": True})

    assert _client(handler).get("/x").json() == {"ok": True}
