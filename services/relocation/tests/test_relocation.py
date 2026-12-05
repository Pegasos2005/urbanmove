import time

import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from availability import transitions as tr
from relocation.main import (
    app,
    get_availability,
    get_publisher,
    get_repository,
    make_handlers,
    minutes_between,
)
from relocation.repository import CLAIM_STALE_SECONDS, RelocationRepository
from urbanmove_common.auth import Role
from urbanmove_common.clients import VehicleNotAvailable, VehicleSnapshot
from urbanmove_common.events import build_event
from urbanmove_common.http import DependencyUnavailable
from urbanmove_common.testing import FakePublisher, auth_header, create_table

STAFF = auth_header("tec-1", Role.MAINTENANCE)
USER = auth_header("u1")


class FakeAvailability:
    """Imita `GET /availability` y `POST /vehicles/{id}/transition` con la tabla real T10/T14."""

    def __init__(self) -> None:
        self.vehicles: dict[str, dict] = {}
        for i in range(1, 5):
            self.add(f"bike-{i}", "triana")
        self.add("scooter-1", "triana", "SCOOTER")
        self.add("bike-9", "vegueta")
        self.calls: list[tuple[str, str, str | None]] = []
        self.down = False
        # Vehículos que alguien reserva justo después de listarlos.
        self.snatched: set[str] = set()
        # Cae tras N transiciones correctas.
        self.down_after: int | None = None

    def add(self, vehicle_id, zone_id, vtype="BIKE", status=tr.AVAILABLE):
        self.vehicles[vehicle_id] = {
            "status": status,
            "zone_id": zone_id,
            "type": vtype,
            "related_id": None,
            "reason": None,
        }

    def list_available(self, zone_id, vehicle_type=None):
        if self.down:
            raise DependencyUnavailable("availability", "timeout")
        return [
            VehicleSnapshot(vid, v["type"], v["zone_id"], v["status"])
            for vid, v in sorted(self.vehicles.items())
            if v["zone_id"] == zone_id
            and v["status"] == tr.AVAILABLE
            and (vehicle_type is None or v["type"] == vehicle_type)
        ]

    def transition(self, vehicle_id, to, reason, related_id, zone_id=None):
        if self.down or (self.down_after is not None and len(self.calls) >= self.down_after):
            raise DependencyUnavailable("availability", "timeout")
        if vehicle_id in self.snatched:
            self.snatched.discard(vehicle_id)
            self.vehicles[vehicle_id]["status"] = tr.RESERVED
        vehicle = self.vehicles.get(vehicle_id)
        if vehicle is None:
            raise VehicleNotAvailable(vehicle_id, "NOT_FOUND")
        same = (
            vehicle["status"] == to
            and vehicle["related_id"] == related_id
            and vehicle["reason"] == reason
        )
        transition = tr.find_manual(to, reason)
        allowed = transition is not None and vehicle["status"] in transition.sources
        if allowed and transition.source_reason and vehicle["reason"] != transition.source_reason:
            allowed = False
        if not same and not allowed:
            raise VehicleNotAvailable(
                vehicle_id, "No se puede", vehicle["status"], vehicle["zone_id"], vehicle["type"]
            )
        self.calls.append((vehicle_id, to, zone_id))
        vehicle.update(status=to, related_id=related_id, reason=reason)
        if zone_id:
            vehicle["zone_id"] = zone_id
        return VehicleSnapshot(vehicle_id, vehicle["type"], vehicle["zone_id"], to)

    def where(self, vehicle_id) -> tuple[str, str]:
        v = self.vehicles[vehicle_id]
        return v["status"], v["zone_id"]


class Ctx:
    def __init__(self, client, repo, publisher, availability) -> None:
        self.client = client
        self.repo = repo
        self.publisher = publisher
        self.availability = availability
        self.handlers = make_handlers(repo, publisher)

    def create(self, source="triana", target="vegueta", vtype="BIKE", quantity=2, **extra):
        body = {
            "source_zone_id": source,
            "target_zone_id": target,
            "vehicle_type": vtype,
            "quantity": quantity,
            **extra,
        }
        return self.client.post("/relocation-orders", json=body, headers=STAFF)

    def post(self, order_id, action, body=None, headers=STAFF):
        return self.client.post(
            f"/relocation-orders/{order_id}/{action}", json=body, headers=headers
        )

    def hotspot(self, target="vegueta", source="triana", quantity=3, vtype="BIKE"):
        event = build_event(
            "DemandHotspotDetected",
            "relocation-planner",
            {
                "target_zone_id": target,
                "source_zone_id": source,
                "vehicle_type": vtype,
                "available": 1,
                "demand_last_hour": 14,
                "suggested_quantity": quantity,
                "window_start": "2026-12-02T09:00:00+00:00",
                "window_end": "2026-12-02T10:00:00+00:00",
            },
        )
        self.handlers["DemandHotspotDetected"](event)
        return event


@pytest.fixture
def ctx():
    with mock_aws():
        repo = RelocationRepository(create_table("relocation", "order_id"))
        publisher, availability = FakePublisher(), FakeAvailability()
        app.dependency_overrides.update(
            {
                get_repository: lambda: repo,
                get_publisher: lambda: publisher,
                get_availability: lambda: availability,
            }
        )
        yield Ctx(TestClient(app), repo, publisher, availability)
        app.dependency_overrides.clear()


def _started(ctx, quantity=2) -> dict:
    order_id = ctx.create(quantity=quantity).json()["order_id"]
    resp = ctx.post(order_id, "start")
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------------------- ciclo completo


def test_full_relocation_cycle(ctx):
    created = ctx.create(quantity=2, notes="Refuerzo para la tarde")
    assert created.status_code == 201
    order = created.json()
    assert (order["status"], order["origin"], order["created_by"]) == ("CREATED", "MANUAL", "tec-1")
    oid = order["order_id"]
    created_event = ctx.publisher.last("RelocationOrderCreated")["data"]
    assert created_event == {
        "order_id": oid,
        "source_zone_id": "triana",
        "target_zone_id": "vegueta",
        "vehicle_type": "BIKE",
        "quantity": 2,
        "origin": "MANUAL",
    }

    assigned = ctx.post(oid, "assign", {"assigned_to": "tec-2"}).json()
    assert (assigned["status"], assigned["assigned_to"]) == ("ASSIGNED", "tec-2")

    started = ctx.post(oid, "start").json()
    assert started["status"] == "IN_PROGRESS"
    # Solo bicis de la zona origen, hasta `quantity`.
    assert started["vehicle_ids"] == ["bike-1", "bike-2"]
    assert started["moved_count"] == 2
    assert started["started_at"]
    assert ctx.availability.where("bike-1") == ("WITHDRAWN", "triana")
    assert ctx.availability.where("bike-3") == ("AVAILABLE", "triana")
    assert ctx.availability.where("scooter-1") == ("AVAILABLE", "triana")

    done = ctx.post(oid, "complete").json()
    assert done["status"] == "COMPLETED"
    assert done["delivered_vehicle_ids"] == ["bike-1", "bike-2"]
    assert done["delay_min"] >= 0
    assert ctx.availability.where("bike-1") == ("AVAILABLE", "vegueta")
    assert ctx.availability.where("bike-2") == ("AVAILABLE", "vegueta")

    completed = ctx.publisher.last("RelocationOrderCompleted")["data"]
    assert completed == {
        "order_id": oid,
        "vehicle_ids": ["bike-1", "bike-2"],
        "source_zone_id": "triana",
        "target_zone_id": "vegueta",
        "delay_min": done["delay_min"],
    }
    changes = [
        (e["data"]["from_status"], e["data"]["to_status"])
        for e in ctx.publisher.events
        if e["event_type"] == "RelocationOrderStatusChanged"
    ]
    assert changes == [
        ("CREATED", "ASSIGNED"),
        ("ASSIGNED", "IN_PROGRESS"),
        ("IN_PROGRESS", "COMPLETED"),
    ]
    # Al cerrarse, la zona destino admite otra orden.
    assert ctx.create().status_code == 201


def test_start_without_assign_assigns_caller(ctx):
    started = _started(ctx)
    assert started["assigned_to"] == "tec-1"


def test_get_and_list_orders(ctx):
    first = ctx.create(target="vegueta").json()
    second = ctx.create(target="las-canteras").json()
    ctx.post(second["order_id"], "assign")
    assert ctx.client.get(f"/relocation-orders/{first['order_id']}", headers=STAFF).json() == first
    listed = ctx.client.get("/relocation-orders", headers=STAFF).json()
    assert [o["order_id"] for o in listed] == [second["order_id"], first["order_id"]]
    assigned = ctx.client.get("/relocation-orders?status=ASSIGNED", headers=STAFF).json()
    assert [o["order_id"] for o in assigned] == [second["order_id"]]
    assert ctx.client.get("/relocation-orders/nope", headers=STAFF).status_code == 404


def test_minutes_between_rounds_up():
    assert minutes_between("2026-12-02T10:00:00+00:00", "2026-12-02T10:00:01+00:00") == 1
    assert minutes_between("2026-12-02T10:00:00+00:00", "2026-12-02T10:30:00+00:00") == 30
    assert minutes_between(None, "2026-12-02T10:00:00+00:00") == 0


# ---------------------------------------------------------------------------- una orden por zona


def test_one_open_order_per_target_zone(ctx):
    first = ctx.create().json()["order_id"]
    resp = ctx.create(source="mesa-y-lopez")
    assert resp.status_code == 409
    assert resp.json()["detail"] == {"message": "ORDER_ALREADY_OPEN", "order_id": first}
    # Otra zona destino sí puede tener su orden.
    assert ctx.create(target="las-canteras").status_code == 201


def test_cancelled_order_frees_the_zone(ctx):
    oid = ctx.create().json()["order_id"]
    assert ctx.post(oid, "cancel").json()["status"] == "CANCELLED"
    assert ctx.create().status_code == 201


# ---------------------------------------------------------------------------- hotspots


def test_hotspot_creates_auto_order(ctx):
    event = ctx.hotspot(quantity=3)
    [order] = ctx.repo.list()
    assert (order["origin"], order["status"], order["quantity"]) == ("AUTO", "CREATED", 3)
    assert (order["source_zone_id"], order["target_zone_id"]) == ("triana", "vegueta")
    assert order["created_by"] == "relocation-planner"
    assert order["hotspot"]["demand_last_hour"] == 14
    assert order["hotspot"]["event_id"] == event["event_id"]
    assert ctx.publisher.last("RelocationOrderCreated")["data"]["origin"] == "AUTO"


def test_hotspot_is_ignored_if_zone_already_has_open_order(ctx):
    ctx.create()
    ctx.hotspot()
    duplicate = ctx.hotspot()
    ctx.handlers["DemandHotspotDetected"](duplicate)  # mismo evento redelivered
    assert len(ctx.repo.list()) == 1
    assert ctx.publisher.types() == ["RelocationOrderCreated"]


def test_hotspot_with_same_source_and_target_is_discarded(ctx):
    ctx.hotspot(target="triana", source="triana")
    assert ctx.repo.list() == []


def test_hotspot_quantity_is_clamped(ctx):
    ctx.hotspot(quantity=0)
    assert ctx.repo.list()[0]["quantity"] == 1


# ---------------------------------------------------------------------------- start con incidencias


def test_vehicle_snatched_between_list_and_withdraw_is_skipped(ctx):
    ctx.availability.snatched.add("bike-1")
    started = _started(ctx, quantity=2)
    # bike-1 se reservó entre medias: se sigue con los siguientes candidatos.
    assert started["vehicle_ids"] == ["bike-2", "bike-3"]
    assert started["rejected_vehicle_ids"] == ["bike-1"]
    assert started["moved_count"] == 2


def test_fewer_vehicles_than_requested_records_real_count(ctx):
    ctx.availability.snatched.update({"bike-2", "bike-3"})
    started = _started(ctx, quantity=4)
    assert started["vehicle_ids"] == ["bike-1", "bike-4"]
    assert (started["quantity"], started["moved_count"]) == (4, 2)


def test_start_without_available_vehicles_is_409_and_order_stays(ctx):
    oid = ctx.create(source="mesa-y-lopez", target="vegueta").json()["order_id"]
    resp = ctx.post(oid, "start")
    assert resp.status_code == 409
    assert resp.json()["detail"]["message"] == "NO_VEHICLES_AVAILABLE"
    order = ctx.repo.get(oid)
    assert order["status"] == "CREATED"
    assert "start_claim" not in order
    # Llegan vehículos a la zona origen y se puede volver a intentar.
    ctx.availability.add("bike-20", "mesa-y-lopez")
    assert ctx.post(oid, "start").json()["vehicle_ids"] == ["bike-20"]


def test_start_with_availability_down_is_503(ctx):
    oid = ctx.create().json()["order_id"]
    ctx.availability.down = True
    assert ctx.post(oid, "start").status_code == 503
    assert ctx.repo.get(oid)["status"] == "CREATED"
    assert "start_claim" not in ctx.repo.get(oid)
    ctx.availability.down = False
    assert ctx.post(oid, "start").status_code == 200


def test_availability_down_mid_start_keeps_moved_vehicles(ctx):
    ctx.availability.down_after = 1
    started = _started(ctx, quantity=3)
    assert started["vehicle_ids"] == ["bike-1"]
    assert started["moved_count"] == 1


def test_concurrent_start_is_rejected(ctx):
    oid = ctx.create().json()["order_id"]
    ctx.repo.claim_start(oid, "otra-peticion", ("CREATED", "ASSIGNED"))
    resp = ctx.post(oid, "start")
    assert resp.status_code == 409
    assert ctx.availability.calls == []


def test_stale_start_claim_is_taken_over(ctx):
    oid = ctx.create().json()["order_id"]
    ctx.repo.table.update_item(
        Key={"order_id": oid},
        UpdateExpression="SET start_claim = :c, start_claimed_at = :t",
        ExpressionAttributeValues={
            ":c": "muerta",
            ":t": int(time.time()) - CLAIM_STALE_SECONDS - 1,
        },
    )
    assert ctx.post(oid, "start").status_code == 200


def test_order_cancelled_during_start_returns_vehicles(ctx, monkeypatch):
    oid = ctx.create().json()["order_id"]
    original = ctx.availability.list_available

    def list_then_cancel(*args, **kwargs):
        result = original(*args, **kwargs)
        assert ctx.post(oid, "cancel").status_code == 200
        return result

    monkeypatch.setattr(ctx.availability, "list_available", list_then_cancel)
    resp = ctx.post(oid, "start")
    assert resp.status_code == 409
    assert ctx.availability.where("bike-1") == ("AVAILABLE", "triana")
    assert ctx.availability.where("bike-2") == ("AVAILABLE", "triana")


# ---------------------------------------------------------------------------- complete / cancel


def test_complete_skips_vehicle_rejected_by_availability(ctx):
    started = _started(ctx)
    ctx.availability.vehicles["bike-2"]["status"] = tr.RETIRED  # dado de baja mientras tanto
    done = ctx.post(started["order_id"], "complete").json()
    assert done["delivered_vehicle_ids"] == ["bike-1"]
    assert done["rejected_vehicle_ids"] == ["bike-2"]
    assert ctx.publisher.last("RelocationOrderCompleted")["data"]["vehicle_ids"] == ["bike-1"]


def test_complete_retry_after_availability_down_is_idempotent(ctx):
    started = _started(ctx)
    oid = started["order_id"]
    ctx.availability.down_after = len(ctx.availability.calls) + 1  # cae tras mover bike-1
    assert ctx.post(oid, "complete").status_code == 503
    assert ctx.repo.get(oid)["status"] == "IN_PROGRESS"
    ctx.availability.down_after = None
    done = ctx.post(oid, "complete").json()
    assert done["delivered_vehicle_ids"] == ["bike-1", "bike-2"]
    assert ctx.availability.where("bike-1") == ("AVAILABLE", "vegueta")


def test_cancel_in_progress_returns_vehicles_to_source(ctx):
    started = _started(ctx)
    cancelled = ctx.post(started["order_id"], "cancel").json()
    assert cancelled["status"] == "CANCELLED"
    assert cancelled["returned_vehicle_ids"] == ["bike-1", "bike-2"]
    assert ctx.availability.where("bike-1") == ("AVAILABLE", "triana")
    event = ctx.publisher.last("RelocationOrderStatusChanged")["data"]
    assert (event["from_status"], event["to_status"]) == ("IN_PROGRESS", "CANCELLED")


@pytest.mark.parametrize(
    ("action", "status"),
    [
        ("assign", "IN_PROGRESS"),
        ("start", "IN_PROGRESS"),
        ("complete", "CREATED"),
        ("assign", "COMPLETED"),
        ("cancel", "COMPLETED"),
        ("start", "CANCELLED"),
        ("complete", "CANCELLED"),
    ],
)
def test_invalid_transitions_are_409(ctx, action, status):
    oid = ctx.create().json()["order_id"]
    if status in ("IN_PROGRESS", "COMPLETED"):
        ctx.post(oid, "start")
    if status == "COMPLETED":
        ctx.post(oid, "complete")
    if status == "CANCELLED":
        ctx.post(oid, "cancel")
    assert ctx.repo.get(oid)["status"] == status
    assert ctx.post(oid, action).status_code == 409


def test_actions_on_unknown_order_are_404(ctx):
    for action in ("assign", "start", "complete", "cancel"):
        assert ctx.post("nope", action).status_code == 404


# ---------------------------------------------------------------------------- validación y permisos


@pytest.mark.parametrize(
    "body",
    [
        {
            "source_zone_id": "triana",
            "target_zone_id": "triana",
            "vehicle_type": "BIKE",
            "quantity": 1,
        },
        {
            "source_zone_id": "triana",
            "target_zone_id": "vegueta",
            "vehicle_type": "CAR",
            "quantity": 1,
        },
        {
            "source_zone_id": "triana",
            "target_zone_id": "vegueta",
            "vehicle_type": "BIKE",
            "quantity": 0,
        },
        {
            "source_zone_id": "triana",
            "target_zone_id": "vegueta",
            "vehicle_type": "BIKE",
            "quantity": 21,
        },
        {"source_zone_id": "", "target_zone_id": "vegueta", "vehicle_type": "BIKE", "quantity": 1},
        {"target_zone_id": "vegueta", "vehicle_type": "BIKE", "quantity": 1},
    ],
)
def test_create_validation(ctx, body):
    assert ctx.client.post("/relocation-orders", json=body, headers=STAFF).status_code == 422


def test_requires_maintenance_role(ctx):
    oid = ctx.create().json()["order_id"]
    assert ctx.client.get("/relocation-orders").status_code == 401
    assert ctx.client.get("/relocation-orders", headers=USER).status_code == 403
    assert ctx.client.post("/relocation-orders", json={}, headers=USER).status_code == 403
    assert ctx.post(oid, "start", headers=USER).status_code == 403
    admin = auth_header("admin", Role.ADMIN)
    assert ctx.client.get("/relocation-orders", headers=admin).status_code == 200
