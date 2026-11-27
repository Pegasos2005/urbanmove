import json

import httpx
import pytest

from reservation_expiry import handler as lambda_module
from urbanmove_common.events import build_event
from urbanmove_common.http import ServiceClient
from urbanmove_common.tokens import Role, decode_token


def _record(message_id: str, reservation_id: str, correlation_id: str = "corr-1") -> dict:
    event = build_event(
        "VehicleReserved",
        "reservations",
        {"reservation_id": reservation_id, "user_id": "u1", "vehicle_id": "bike-1"},
        correlation_id=correlation_id,
    )
    # Formato en que EventBridge entrega a SQS y SQS a Lambda.
    body = {"detail-type": event["event_type"], "source": event["source"], "detail": event}
    return {"messageId": message_id, "body": json.dumps(body)}


@pytest.fixture
def requests_seen(monkeypatch):
    """Sustituye el cliente HTTP por uno con transporte simulado según reservation_id."""
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        reservation_id = request.url.path.split("/")[2]
        if reservation_id == "caida":
            return httpx.Response(503)
        if reservation_id == "no-existe":
            return httpx.Response(404, json={"detail": "Reserva no encontrada"})
        if reservation_id == "prohibido":
            return httpx.Response(403, json={"detail": "Rol insuficiente"})
        expired = reservation_id != "aun-vigente"
        status = "EXPIRED" if expired else "PENDING"
        return httpx.Response(
            200, json={"reservation_id": reservation_id, "expired": expired, "status": status}
        )

    client = ServiceClient(
        "reservations",
        "http://reservations",
        "reservation-expiry",
        retries=0,
        transport=httpx.MockTransport(respond),
    )
    monkeypatch.setattr(lambda_module, "_client", client)
    return seen


def test_expires_reservation(requests_seen):
    result = lambda_module.handler({"Records": [_record("m1", "r1", "corr-xyz")]})
    assert result == {"batchItemFailures": []}
    request = requests_seen[0]
    assert request.method == "POST"
    assert request.url.path == "/reservations/r1/expire"
    # Propaga el correlation id del evento y se autentica como SERVICE.
    assert request.headers["x-correlation-id"] == "corr-xyz"
    assert decode_token(request.headers["authorization"].split()[1]).role == Role.SERVICE


def test_noop_and_missing_reservation_are_successes(requests_seen):
    records = [_record("m1", "aun-vigente"), _record("m2", "no-existe")]
    assert lambda_module.handler({"Records": records}) == {"batchItemFailures": []}


def test_partial_batch_failure_only_reports_failed_messages(requests_seen):
    records = [_record("ok", "r1"), _record("ko", "caida"), _record("ok2", "r2")]
    result = lambda_module.handler({"Records": records})
    assert result == {"batchItemFailures": [{"itemIdentifier": "ko"}]}


def test_unexpected_status_is_retried(requests_seen):
    result = lambda_module.handler({"Records": [_record("m1", "prohibido")]})
    assert result == {"batchItemFailures": [{"itemIdentifier": "m1"}]}


def test_malformed_message_goes_to_failures(requests_seen):
    result = lambda_module.handler({"Records": [{"messageId": "bad", "body": "no es json"}]})
    assert result == {"batchItemFailures": [{"itemIdentifier": "bad"}]}
    assert requests_seen == []


def test_empty_event():
    assert lambda_module.handler({}) == {"batchItemFailures": []}
