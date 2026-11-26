import boto3
import pytest
from moto import mock_aws

from urbanmove_common.correlation import set_correlation_id
from urbanmove_common.events import EventPublisher, build_event

REQUIRED_FIELDS = {
    "event_id",
    "event_type",
    "schema_version",
    "timestamp",
    "source",
    "correlation_id",
    "data",
}


def test_build_event_has_required_envelope_fields():
    event = build_event("VehicleReserved", "reservations", {"vehicle_id": "bike-1"})
    assert event.keys() >= REQUIRED_FIELDS
    assert event["source"] == "urbanmove.reservations"


def test_build_event_uses_current_correlation_id():
    set_correlation_id("corr-123")
    try:
        assert build_event("X", "urbanmove.test", {})["correlation_id"] == "corr-123"
    finally:
        set_correlation_id(None)


@pytest.fixture
def events_client(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    with mock_aws():
        client = boto3.client("events", region_name="us-east-1")
        client.create_event_bus(Name="test-bus")
        yield client


def test_publish_returns_event_id(events_client):
    publisher = EventPublisher(bus_name="test-bus", client=events_client)
    event = build_event("ZoneCreated", "zones", {"zone_id": "z1"})
    assert publisher.publish(event) == event["event_id"]
