import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from telemetry.main import app, get_incidents, get_publisher, get_repository, make_handlers
from telemetry.repository import IncidentRepository, TelemetryRepository
from urbanmove_common.auth import Role
from urbanmove_common.consumer import EventConsumer, ProcessedEvents
from urbanmove_common.events import build_event
from urbanmove_common.testing import FakePublisher, auth_header, create_table

SERVICE = auth_header("service:test", Role.SERVICE)
STAFF = auth_header("tec-1", Role.MAINTENANCE)
USER = auth_header("u1")


class Ctx:
    def __init__(self, client, repo, incidents, processed, publisher) -> None:
        self.client = client
        self.repo = repo
        self.incidents = incidents
        self.publisher = publisher
        self.consumer = EventConsumer(
            "telemetry-events",
            make_handlers(repo, incidents, publisher),
            processed=ProcessedEvents(processed),
            sqs_client=object(),
        )

    def emit(self, event_type: str, **data):
        event = build_event(event_type, "test", data)
        assert self.consumer.handle(event)
        return event

    def buy(self, vehicle_id="bike-1", vtype="BIKE", zone="triana"):
        return self.emit(
            "VehiclePurchased", vehicle_id=vehicle_id, type=vtype, initial_zone_id=zone
        )

    def ride(self, vehicle_id="bike-1", vtype="BIKE", minutes=10, km=2.5, dest="vegueta"):
        return self.emit(
            "RideFinished",
            ride_id="r1",
            vehicle_id=vehicle_id,
            vehicle_type=vtype,
            duration_min=minutes,
            distance_km=km,
            destination_zone_id=dest,
        )

    def reading(self, vehicle_id="bike-1"):
        return self.repo.get(vehicle_id)


@pytest.fixture
def ctx(monkeypatch):
    monkeypatch.setenv("BATTERY_LOW_THRESHOLD", "20")
    monkeypatch.setenv("USES_BEFORE_REVISION", "50")
    monkeypatch.delenv("BATTERY_DRAIN_BIKE", raising=False)
    monkeypatch.delenv("BATTERY_DRAIN_SCOOTER", raising=False)
    with mock_aws():
        telemetry = create_table("telemetry", "vehicle_id")
        processed = create_table("telemetry-processed", "event_id")
        incidents_table = create_table(
            "incidents", "incident_id", gsis=[("vehicle-index", "vehicle_id", "created_at")]
        )
        repo = TelemetryRepository(telemetry, processed)
        incidents = IncidentRepository(incidents_table)
        publisher = FakePublisher()
        app.dependency_overrides[get_repository] = lambda: repo
        app.dependency_overrides[get_incidents] = lambda: incidents
        app.dependency_overrides[get_publisher] = lambda: publisher
        yield Ctx(TestClient(app), repo, incidents, processed, publisher)
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------- eventos


def test_purchase_creates_initial_reading(ctx):
    ctx.buy()
    r = ctx.reading()
    assert (r["battery_pct"], r["km_total"], r["uses_since_revision"]) == (100, 0, 0)
    assert r["zone_id"] == "triana"
    # Reenviar la compra (otro event_id) no reinicia una lectura ya existente.
    ctx.ride()
    ctx.buy()
    assert ctx.reading()["uses_since_revision"] == 1


def test_ride_finished_drains_battery_by_type(ctx):
    ctx.buy("bike-1")
    ctx.buy("scooter-1", "SCOOTER")
    ctx.ride("bike-1", "BIKE", minutes=10, km=2.5)
    ctx.ride("scooter-1", "SCOOTER", minutes=10, km=3)
    bike, scooter = ctx.reading("bike-1"), ctx.reading("scooter-1")
    assert bike["battery_pct"] == 95  # 0,5 %/min
    assert scooter["battery_pct"] == 90  # 1 %/min
    assert bike["km_total"] == 2.5
    assert bike["uses_since_revision"] == 1
    assert bike["zone_id"] == "vegueta"
    reported = ctx.publisher.last("TelemetryReported")["data"]
    assert reported["vehicle_id"] == "scooter-1"
    assert reported["battery_pct"] == 90


def test_battery_never_goes_below_zero(ctx):
    ctx.buy("scooter-1", "SCOOTER")
    ctx.ride("scooter-1", "SCOOTER", minutes=500)
    assert ctx.reading("scooter-1")["battery_pct"] == 0


def test_duplicate_ride_finished_drains_only_once(ctx):
    ctx.buy()
    event = ctx.ride(minutes=10, km=1)
    assert ctx.consumer.handle(event)  # reentrega del mismo mensaje
    assert ctx.consumer.stats["skipped"] == 1
    r = ctx.reading()
    assert (r["battery_pct"], r["km_total"], r["uses_since_revision"]) == (95, 1, 1)
    assert ctx.publisher.types().count("TelemetryReported") == 1


def test_duplicate_is_rejected_by_transaction_even_without_processed_check(ctx):
    """Si el proceso cayó tras escribir y antes de marcar, la transacción evita el doble cobro."""
    ctx.buy()
    event = ctx.ride(minutes=10)
    handlers = make_handlers(ctx.repo, ctx.incidents, ctx.publisher)
    handlers["RideFinished"](event)  # sin pasar por ProcessedEvents.seen
    assert ctx.reading()["battery_pct"] == 95
    assert ctx.publisher.types().count("TelemetryReported") == 1


def test_ride_for_vehicle_without_reading_starts_from_full_battery(ctx):
    ctx.ride("bike-9", minutes=4)
    assert ctx.reading("bike-9")["battery_pct"] == 98


def test_charge_task_restores_battery(ctx):
    ctx.buy()
    ctx.ride(minutes=100)
    ctx.emit("MaintenanceTaskCompleted", order_id="mo-1", vehicle_id="bike-1", task_type="CHARGE")
    assert ctx.reading()["battery_pct"] == 100
    assert ctx.reading()["uses_since_revision"] == 1
    assert ctx.publisher.last("TelemetryReported")["data"]["battery_pct"] == 100


@pytest.mark.parametrize("task_type", ["REPAIR", "INSPECTION"])
def test_repair_or_inspection_resets_uses(ctx, task_type):
    ctx.buy()
    ctx.ride()
    ctx.ride()
    ctx.emit("MaintenanceTaskCompleted", order_id="mo-1", vehicle_id="bike-1", task_type=task_type)
    r = ctx.reading()
    assert r["uses_since_revision"] == 0
    assert r["battery_pct"] == 90  # la batería no cambia


def test_returned_to_service_reports_and_resolves_incidents(ctx):
    ctx.buy()
    ctx.client.post("/incidents", json={"vehicle_id": "bike-1", "kind": "BREAKDOWN"}, headers=USER)
    ctx.emit(
        "VehicleReturnedToService",
        order_id="mo-1",
        vehicle_id="bike-1",
        zone_id="las-canteras",
        out_of_service_min=30,
    )
    assert ctx.reading()["zone_id"] == "las-canteras"
    reported = ctx.publisher.last("TelemetryReported")["data"]
    assert reported["battery_pct"] == 100
    [incident] = ctx.incidents.list("bike-1")
    assert incident["status"] == "RESOLVED"
    assert incident["resolved_by"] == "mo-1"


# ---------------------------------------------------------------------------- API


def test_simulated_reading_publishes_and_shows_in_alerts(ctx):
    ctx.buy()
    resp = ctx.client.post("/telemetry/bike-1", json={"battery_pct": 12}, headers=SERVICE)
    assert resp.status_code == 200
    assert resp.json()["battery_pct"] == 12
    assert ctx.publisher.last("TelemetryReported")["data"]["battery_pct"] == 12
    alerts = ctx.client.get("/telemetry/alerts", headers=STAFF).json()
    assert alerts == [
        {
            "vehicle_id": "bike-1",
            "reasons": ["BATTERY_LOW"],
            "battery_pct": 12,
            "uses_since_revision": 0,
            "zone_id": "triana",
            "open_incidents": [],
        }
    ]


def test_alerts_include_usage_and_incidents(ctx, monkeypatch):
    monkeypatch.setenv("USES_BEFORE_REVISION", "2")
    ctx.buy("bike-1")
    ctx.buy("bike-2")
    ctx.buy("bike-3")
    ctx.ride("bike-1")
    ctx.ride("bike-1")
    incident = ctx.client.post(
        "/incidents", json={"vehicle_id": "bike-2", "kind": "LOCKED"}, headers=STAFF
    ).json()
    alerts = {a["vehicle_id"]: a for a in ctx.client.get("/telemetry/alerts", headers=STAFF).json()}
    assert set(alerts) == {"bike-1", "bike-2"}
    assert alerts["bike-1"]["reasons"] == ["USAGE"]
    assert alerts["bike-2"]["reasons"] == ["INCIDENT"]
    assert alerts["bike-2"]["open_incidents"] == [incident["incident_id"]]


def test_get_reading(ctx):
    ctx.buy()
    resp = ctx.client.get("/telemetry/bike-1", headers=STAFF)
    assert resp.status_code == 200
    assert resp.json()["battery_pct"] == 100
    assert ctx.client.get("/telemetry/nope", headers=STAFF).status_code == 404


def test_location_is_validated_and_stored(ctx):
    ctx.buy()
    bad = ctx.client.post(
        "/telemetry/bike-1", json={"location": {"lat": 200, "lon": 0}}, headers=SERVICE
    )
    assert bad.status_code == 422
    ok = ctx.client.post(
        "/telemetry/bike-1", json={"location": {"lat": 28.1, "lon": -15.4}}, headers=SERVICE
    )
    assert ok.json()["location"] == {"lat": 28.1, "lon": -15.4}
    assert (
        ctx.client.post("/telemetry/bike-1", json={"battery_pct": 101}, headers=SERVICE).status_code
        == 422
    )


def test_permissions(ctx):
    ctx.buy()
    assert ctx.client.post("/telemetry/bike-1", json={}, headers=USER).status_code == 403
    assert ctx.client.post("/telemetry/bike-1", json={}, headers=STAFF).status_code == 403
    assert ctx.client.get("/telemetry/bike-1", headers=USER).status_code == 403
    assert ctx.client.get("/telemetry/alerts", headers=USER).status_code == 403
    assert ctx.client.get("/incidents", headers=USER).status_code == 403
    assert ctx.client.get("/telemetry/alerts").status_code == 401


def test_user_reports_incident(ctx):
    ctx.buy()
    resp = ctx.client.post(
        "/incidents",
        json={"vehicle_id": "bike-1", "kind": "VANDALISM", "description": "Rueda pinchada"},
        headers=USER,
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "OPEN"
    assert body["reported_by"] == "u1"
    event = ctx.publisher.last("IncidentReported")["data"]
    assert event == {
        "incident_id": body["incident_id"],
        "vehicle_id": "bike-1",
        "kind": "VANDALISM",
        "description": "Rueda pinchada",
        "reported_by": "u1",
        "reporter_role": "USER",
    }
    listed = ctx.client.get("/incidents?vehicle_id=bike-1&status=OPEN", headers=STAFF).json()
    assert [i["incident_id"] for i in listed] == [body["incident_id"]]
    assert ctx.client.get("/incidents?status=RESOLVED", headers=STAFF).json() == []


def test_incident_validation(ctx):
    ctx.buy()
    bad_kind = ctx.client.post(
        "/incidents", json={"vehicle_id": "bike-1", "kind": "X"}, headers=USER
    )
    assert bad_kind.status_code == 422
    unknown = ctx.client.post(
        "/incidents", json={"vehicle_id": "fantasma", "kind": "OTHER"}, headers=USER
    )
    assert unknown.status_code == 404
