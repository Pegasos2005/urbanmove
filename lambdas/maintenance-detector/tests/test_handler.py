import json

import pytest

from maintenance_detector import handler as lambda_module
from urbanmove_common.events import build_event
from urbanmove_common.testing import FakePublisher


def _record(message_id: str, event_type: str, data: dict, correlation_id: str = "corr-1") -> dict:
    source = "telemetry"
    event = build_event(event_type, source, data, correlation_id=correlation_id)
    # Formato en que EventBridge entrega a SQS y SQS a Lambda.
    body = {"detail-type": event["event_type"], "source": event["source"], "detail": event}
    return {"messageId": message_id, "body": json.dumps(body)}


def _telemetry(message_id="m1", battery=80.0, uses=3, vehicle_id="bike-1", **kw) -> dict:
    data = {
        "vehicle_id": vehicle_id,
        "battery_pct": battery,
        "km_total": 12.5,
        "uses_since_revision": uses,
        "location": None,
    }
    return _record(message_id, "TelemetryReported", data, **kw)


def _incident(message_id="m1", kind="BREAKDOWN", vehicle_id="bike-1") -> dict:
    data = {
        "incident_id": "inc-1",
        "vehicle_id": vehicle_id,
        "kind": kind,
        "description": "No frena",
        "reported_by": "u1",
        "reporter_role": "USER",
    }
    return _record(message_id, "IncidentReported", data)


@pytest.fixture
def publisher(monkeypatch):
    fake = FakePublisher()
    monkeypatch.setattr(lambda_module, "_publisher", fake)
    monkeypatch.delenv("BATTERY_LOW_THRESHOLD", raising=False)
    monkeypatch.delenv("USES_BEFORE_REVISION", raising=False)
    return fake


def _run(*records) -> dict:
    return lambda_module.handler({"Records": list(records)})


# ---------------------------------------------------------------------------- batería


def test_low_battery_publishes_vehicle_battery_low(publisher):
    assert _run(_telemetry(battery=12.0, correlation_id="corr-xyz")) == {"batchItemFailures": []}
    assert publisher.types() == ["VehicleBatteryLow"]
    event = publisher.events[0]
    assert event["data"] == {"vehicle_id": "bike-1", "battery_pct": 12.0, "threshold": 20.0}
    assert event["source"] == "urbanmove.maintenance-detector"
    # Conserva el correlation id del TelemetryReported de origen.
    assert event["correlation_id"] == "corr-xyz"


@pytest.mark.parametrize(("battery", "alert"), [(19.9, True), (20.0, False), (20.1, False)])
def test_battery_threshold_is_strict(publisher, battery, alert):
    _run(_telemetry(battery=battery))
    assert publisher.types() == (["VehicleBatteryLow"] if alert else [])


def test_battery_threshold_from_env(publisher, monkeypatch):
    monkeypatch.setenv("BATTERY_LOW_THRESHOLD", "50")
    _run(_telemetry(battery=45))
    assert publisher.last("VehicleBatteryLow")["data"]["threshold"] == 50.0


def test_missing_battery_does_not_alert(publisher):
    _run(_telemetry(battery=None))
    assert publisher.events == []


# ---------------------------------------------------------------------------- uso


@pytest.mark.parametrize(("uses", "alert"), [(49, False), (50, True), (51, True)])
def test_usage_threshold_is_inclusive(publisher, uses, alert):
    _run(_telemetry(uses=uses))
    assert publisher.types() == (["VehicleMaintenanceRequired"] if alert else [])


def test_usage_alert_payload(publisher):
    _run(_telemetry(uses=50))
    data = publisher.last("VehicleMaintenanceRequired")["data"]
    assert data == {
        "vehicle_id": "bike-1",
        "reason": "USAGE",
        "details": {"uses_since_revision": 50, "threshold": 50},
    }


def test_usage_threshold_from_env(publisher, monkeypatch):
    monkeypatch.setenv("USES_BEFORE_REVISION", "5")
    _run(_telemetry(uses=5))
    assert publisher.types() == ["VehicleMaintenanceRequired"]


def test_low_battery_and_usage_in_same_reading(publisher):
    _run(_telemetry(battery=5, uses=60))
    assert sorted(publisher.types()) == ["VehicleBatteryLow", "VehicleMaintenanceRequired"]


def test_healthy_reading_publishes_nothing(publisher):
    assert _run(_telemetry(battery=80, uses=3)) == {"batchItemFailures": []}
    assert publisher.events == []


# ---------------------------------------------------------------------------- incidencias


@pytest.mark.parametrize("kind", ["BREAKDOWN", "VANDALISM", "LOCKED"])
def test_blocking_incident_requires_maintenance(publisher, kind):
    _run(_incident(kind=kind))
    event = publisher.last("VehicleMaintenanceRequired")
    assert event["data"]["reason"] == "INCIDENT"
    assert event["data"]["details"]["kind"] == kind
    assert event["data"]["details"]["incident_id"] == "inc-1"


@pytest.mark.parametrize("kind", ["MISSING", "OTHER"])
def test_non_blocking_incident_publishes_nothing(publisher, kind):
    _run(_incident(kind=kind))
    assert publisher.events == []


def test_unexpected_event_type_is_ignored(publisher):
    record = _record("m1", "RideFinished", {"vehicle_id": "bike-1"})
    assert _run(record) == {"batchItemFailures": []}
    assert publisher.events == []


# ---------------------------------------------------------------------------- lote y errores


def test_duplicate_message_publishes_again(publisher):
    """Sin estado: el duplicado vuelve a alertar; los consumidores son idempotentes."""
    record = _telemetry(battery=5)
    _run(record, record)
    assert publisher.types() == ["VehicleBatteryLow", "VehicleBatteryLow"]


def test_publish_failure_reports_only_that_message(publisher, monkeypatch):
    def publish(event):
        if event["data"]["vehicle_id"] == "caido":
            raise RuntimeError("EventBridge no responde")
        return FakePublisher.publish(publisher, event)

    monkeypatch.setattr(publisher, "publish", publish)
    result = _run(
        _telemetry("ok", battery=5),
        _telemetry("ko", battery=5, vehicle_id="caido"),
        _incident("ok2"),
    )
    assert result == {"batchItemFailures": [{"itemIdentifier": "ko"}]}
    assert publisher.types() == ["VehicleBatteryLow", "VehicleMaintenanceRequired"]


def test_malformed_message_goes_to_failures(publisher):
    bad_json = {"messageId": "bad", "body": "no es json"}
    no_vehicle = _record("bad2", "TelemetryReported", {"battery_pct": 5})
    result = _run(bad_json, no_vehicle)
    assert result == {"batchItemFailures": [{"itemIdentifier": "bad"}, {"itemIdentifier": "bad2"}]}
    assert publisher.events == []


def test_empty_event(publisher):
    assert lambda_module.handler({}) == {"batchItemFailures": []}
