import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from availability import transitions as tr
from maintenance.main import (
    app,
    get_availability,
    get_publisher,
    get_repository,
    make_handlers,
    minutes_between,
)
from maintenance.repository import MaintenanceRepository
from urbanmove_common.auth import Role
from urbanmove_common.clients import VehicleNotAvailable, VehicleSnapshot
from urbanmove_common.events import build_event
from urbanmove_common.http import DependencyUnavailable
from urbanmove_common.testing import FakePublisher, auth_header, create_table

STAFF = auth_header("tec-1", Role.MAINTENANCE)
USER = auth_header("u1")


class FakeAvailability:
    """Imita `POST /vehicles/{id}/transition` aplicando la tabla real de transiciones T9–T14."""

    def __init__(self) -> None:
        self.vehicles = {
            "bike-1": {"status": tr.AVAILABLE, "zone_id": "triana", "related_id": None},
            "bike-2": {"status": tr.LOW_BATTERY, "zone_id": "vegueta", "related_id": None},
        }
        self.calls: list[tuple[str, str]] = []
        self.down = False

    def transition(self, vehicle_id, to, reason, related_id, zone_id=None):
        if self.down:
            raise DependencyUnavailable("availability", "timeout")
        vehicle = self.vehicles.get(vehicle_id)
        if vehicle is None:
            raise VehicleNotAvailable(vehicle_id, "NOT_FOUND")
        self.calls.append((vehicle_id, to))
        same = vehicle["status"] == to and vehicle["related_id"] == related_id
        transition = tr.find_manual(to, reason)
        if not same and (transition is None or vehicle["status"] not in transition.sources):
            raise VehicleNotAvailable(
                vehicle_id, "No se puede", vehicle["status"], vehicle["zone_id"], "BIKE"
            )
        vehicle.update(status=to, related_id=related_id)
        if zone_id:
            vehicle["zone_id"] = zone_id
        return VehicleSnapshot(vehicle_id, "BIKE", vehicle["zone_id"], to)

    def status(self, vehicle_id="bike-1") -> str:
        return self.vehicles[vehicle_id]["status"]


class Ctx:
    def __init__(self, client, repo, publisher, availability) -> None:
        self.client = client
        self.repo = repo
        self.publisher = publisher
        self.availability = availability
        self.handlers = make_handlers(repo, publisher)

    def create(self, vehicle_id="bike-1", **body):
        return self.client.post(
            "/maintenance-orders", json={"vehicle_id": vehicle_id, **body}, headers=STAFF
        )

    def post(self, order_id, action, body=None, headers=STAFF):
        return self.client.post(
            f"/maintenance-orders/{order_id}/{action}", json=body, headers=headers
        )

    def emit(self, event_type, **data):
        event = build_event(event_type, "maintenance-detector", data)
        self.handlers[event_type](event)
        return event

    def orders(self, vehicle_id="bike-1"):
        return self.repo.list(vehicle_id=vehicle_id)


@pytest.fixture
def ctx():
    with mock_aws():
        table = create_table(
            "maintenance", "order_id", gsis=[("vehicle-index", "vehicle_id", "created_at")]
        )
        repo = MaintenanceRepository(table)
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


def _withdrawn_order(ctx, vehicle_id="bike-1") -> str:
    order_id = ctx.create(vehicle_id).json()["order_id"]
    assert ctx.post(order_id, "withdraw").status_code == 200
    return order_id


# ---------------------------------------------------------------------------- ciclo completo


def test_full_maintenance_cycle(ctx):
    created = ctx.create(reasons=["BATTERY_LOW"], notes="Batería al 12 %")
    assert created.status_code == 201
    order = created.json()
    assert order["status"] == "OPEN"
    assert order["origin"] == "MANUAL"
    assert order["created_by"] == "tec-1"
    oid = order["order_id"]

    assigned = ctx.post(oid, "assign", {"assigned_to": "tec-2"}).json()
    assert (assigned["status"], assigned["assigned_to"]) == ("ASSIGNED", "tec-2")

    withdrawn = ctx.post(oid, "withdraw").json()
    assert withdrawn["status"] == "IN_PROGRESS"
    assert withdrawn["zone_id"] == "triana"
    assert withdrawn["withdrawn_at"]
    assert ctx.availability.status() == "WITHDRAWN"

    started = ctx.post(oid, "tasks", {"type": "CHARGE"})
    assert started.status_code == 201
    task = started.json()["tasks"][0]
    assert task["type"] == "CHARGE"
    assert started.json()["active_task_id"] == task["task_id"]
    assert ctx.availability.status() == "CHARGING"

    completed = ctx.post(oid, f"tasks/{task['task_id']}/complete").json()
    assert completed["tasks"][0]["completed_at"]
    assert completed["tasks"][0]["duration_min"] == 1  # redondeo hacia arriba
    assert completed["active_task_id"] is None
    assert ctx.availability.status() == "READY_FOR_SERVICE"

    returned = ctx.post(oid, "return-to-service", {"zone_id": "las-canteras"}).json()
    assert returned["status"] == "COMPLETED"
    assert returned["return_zone_id"] == "las-canteras"
    assert returned["out_of_service_min"] == 1
    assert ctx.availability.vehicles["bike-1"] == {
        "status": "AVAILABLE",
        "zone_id": "las-canteras",
        "related_id": oid,
    }

    assert ctx.publisher.types() == [
        "MaintenanceOrderCreated",
        "VehicleWithdrawnForMaintenance",
        "MaintenanceTaskStarted",
        "MaintenanceTaskCompleted",
        "VehicleReturnedToService",
    ]
    assert ctx.publisher.last("MaintenanceOrderCreated")["data"] == {
        "order_id": oid,
        "vehicle_id": "bike-1",
        "reasons": ["BATTERY_LOW"],
    }
    assert ctx.publisher.last("VehicleWithdrawnForMaintenance")["data"]["zone_id"] == "triana"
    done = ctx.publisher.last("MaintenanceTaskCompleted")["data"]
    assert (done["task_type"], done["task_id"], done["duration_min"]) == (
        "CHARGE",
        task["task_id"],
        1,
    )
    back = ctx.publisher.last("VehicleReturnedToService")["data"]
    assert back == {
        "order_id": oid,
        "vehicle_id": "bike-1",
        "zone_id": "las-canteras",
        "out_of_service_min": 1,
    }
    # La orden cerrada libera el vehículo: se puede abrir otra.
    assert ctx.create().status_code == 201


def test_several_tasks_in_one_order(ctx):
    oid = _withdrawn_order(ctx, "bike-2")  # desde LOW_BATTERY (T9)
    for task_type, vehicle_status in (("REPAIR", "REPAIRING"), ("CHARGE", "CHARGING")):
        order = ctx.post(oid, "tasks", {"type": task_type}).json()
        assert ctx.availability.status("bike-2") == vehicle_status
        ctx.post(oid, f"tasks/{order['active_task_id']}/complete")
    order = ctx.client.get(f"/maintenance-orders/{oid}", headers=STAFF).json()
    assert [t["type"] for t in order["tasks"]] == ["REPAIR", "CHARGE"]
    assert all(t["completed_at"] for t in order["tasks"])


def test_assign_without_body_assigns_caller(ctx):
    oid = ctx.create().json()["order_id"]
    assert ctx.post(oid, "assign").json()["assigned_to"] == "tec-1"


# ---------------------------------------------------------------------------- una orden por vehículo


def test_manual_order_conflicts_with_open_order(ctx):
    first = ctx.create().json()
    resp = ctx.create()
    assert resp.status_code == 409
    assert resp.json()["detail"] == {"message": "ORDER_ALREADY_OPEN", "order_id": first["order_id"]}
    assert len(ctx.orders()) == 1


def test_alert_creates_auto_order(ctx):
    ctx.emit("VehicleBatteryLow", vehicle_id="bike-2", battery_pct=12, threshold=20)
    [order] = ctx.orders("bike-2")
    assert order["status"] == "OPEN"
    assert order["origin"] == "AUTO"
    assert order["reasons"] == ["BATTERY_LOW"]
    assert ctx.publisher.types() == ["MaintenanceOrderCreated"]


def test_second_alert_adds_reason_to_existing_order(ctx):
    ctx.emit("VehicleBatteryLow", vehicle_id="bike-1", battery_pct=12, threshold=20)
    ctx.emit("VehicleMaintenanceRequired", vehicle_id="bike-1", reason="INCIDENT", details={})
    ctx.emit("VehicleMaintenanceRequired", vehicle_id="bike-1", reason="USAGE", details={})
    [order] = ctx.orders()
    assert order["reasons"] == ["BATTERY_LOW", "INCIDENT", "USAGE"]
    assert ctx.publisher.types() == ["MaintenanceOrderCreated"]


def test_duplicate_alert_is_idempotent(ctx):
    event = ctx.emit("VehicleBatteryLow", vehicle_id="bike-1", battery_pct=12, threshold=20)
    ctx.handlers["VehicleBatteryLow"](event)
    ctx.emit("VehicleBatteryLow", vehicle_id="bike-1", battery_pct=10, threshold=20)
    [order] = ctx.orders()
    assert order["reasons"] == ["BATTERY_LOW"]
    assert ctx.publisher.types().count("MaintenanceOrderCreated") == 1


def test_alert_adds_reason_to_order_in_progress(ctx):
    oid = _withdrawn_order(ctx)
    ctx.emit("VehicleMaintenanceRequired", vehicle_id="bike-1", reason="USAGE", details={})
    assert ctx.repo.get(oid)["reasons"] == ["MANUAL", "USAGE"]


def test_alert_after_completed_order_opens_new_one(ctx):
    oid = _withdrawn_order(ctx)
    order = ctx.post(oid, "tasks", {"type": "INSPECTION"}).json()
    ctx.post(oid, f"tasks/{order['active_task_id']}/complete")
    ctx.post(oid, "return-to-service", {"zone_id": "triana"})
    ctx.emit("VehicleBatteryLow", vehicle_id="bike-1", battery_pct=5, threshold=20)
    statuses = sorted(o["status"] for o in ctx.orders())
    assert statuses == ["COMPLETED", "OPEN"]


def test_lock_items_are_not_orders(ctx):
    ctx.create()
    assert len(ctx.client.get("/maintenance-orders", headers=STAFF).json()) == 1
    lock = ctx.client.get("/maintenance-orders/VEHICLELOCK%23bike-1", headers=STAFF)
    assert lock.status_code == 404


# ---------------------------------------------------------------------------- availability


def test_withdraw_rejected_by_availability_is_409(ctx):
    ctx.availability.vehicles["bike-1"]["status"] = "IN_USE"
    oid = ctx.create().json()["order_id"]
    resp = ctx.post(oid, "withdraw")
    assert resp.status_code == 409
    assert resp.json()["detail"]["vehicle_status"] == "IN_USE"
    assert ctx.repo.get(oid)["status"] == "OPEN"
    assert "VehicleWithdrawnForMaintenance" not in ctx.publisher.types()


def test_return_before_any_task_is_rejected_by_availability(ctx):
    oid = _withdrawn_order(ctx)
    resp = ctx.post(oid, "return-to-service", {"zone_id": "triana"})
    assert resp.status_code == 409  # WITHDRAWN -> AVAILABLE no es T13
    assert ctx.repo.get(oid)["status"] == "IN_PROGRESS"
    assert ctx.availability.status() == "WITHDRAWN"


def test_unknown_vehicle_is_404_on_withdraw(ctx):
    oid = ctx.create("fantasma").json()["order_id"]
    assert ctx.post(oid, "withdraw").status_code == 404


def test_availability_down_is_503_and_order_unchanged(ctx):
    oid = ctx.create().json()["order_id"]
    ctx.availability.down = True
    assert ctx.post(oid, "withdraw").status_code == 503
    assert ctx.repo.get(oid)["status"] == "OPEN"
    ctx.availability.down = False
    assert ctx.post(oid, "withdraw").status_code == 200


def test_withdraw_retry_after_partial_failure_is_safe(ctx):
    """availability aplicó la retirada pero la orden no avanzó: reintentar funciona (related_id)."""
    oid = ctx.create().json()["order_id"]
    ctx.availability.transition("bike-1", "WITHDRAWN", "MAINTENANCE", oid)
    assert ctx.post(oid, "withdraw").json()["status"] == "IN_PROGRESS"


# ---------------------------------------------------------------------------- transiciones inválidas


def test_only_one_task_at_a_time(ctx):
    oid = _withdrawn_order(ctx)
    ctx.post(oid, "tasks", {"type": "CHARGE"})
    assert ctx.post(oid, "tasks", {"type": "REPAIR"}).status_code == 409
    assert ctx.post(oid, "return-to-service", {"zone_id": "triana"}).status_code == 409


def test_task_requires_withdrawn_vehicle(ctx):
    oid = ctx.create().json()["order_id"]
    assert ctx.post(oid, "tasks", {"type": "CHARGE"}).status_code == 409
    assert ctx.availability.calls == []


def test_complete_task_errors(ctx):
    oid = _withdrawn_order(ctx)
    assert ctx.post(oid, "tasks/nope/complete").status_code == 404
    task_id = ctx.post(oid, "tasks", {"type": "CHARGE"}).json()["active_task_id"]
    assert ctx.post(oid, f"tasks/{task_id}/complete").status_code == 200
    assert ctx.post(oid, f"tasks/{task_id}/complete").status_code == 409
    assert ctx.publisher.types().count("MaintenanceTaskCompleted") == 1


def test_cancel(ctx):
    oid = ctx.create().json()["order_id"]
    cancelled = ctx.post(oid, "cancel").json()
    assert cancelled["status"] == "CANCELLED"
    assert cancelled["cancelled_at"]
    assert ctx.post(oid, "cancel").status_code == 409
    assert ctx.post(oid, "withdraw").status_code == 409
    assert ctx.create().status_code == 201  # el bloqueo se liberó


def test_cannot_cancel_or_assign_in_progress_order(ctx):
    oid = _withdrawn_order(ctx)
    assert ctx.post(oid, "cancel").status_code == 409
    assert ctx.post(oid, "assign").status_code == 409
    assert ctx.post(oid, "withdraw").status_code == 409


def test_unknown_order_is_404(ctx):
    assert ctx.client.get("/maintenance-orders/nope", headers=STAFF).status_code == 404
    assert ctx.post("nope", "withdraw").status_code == 404


# ---------------------------------------------------------------------------- validación y permisos


def test_validation(ctx):
    assert ctx.create(reasons=["CAPRICHO"]).status_code == 422
    assert ctx.create(reasons=[]).status_code == 422
    oid = _withdrawn_order(ctx)
    assert ctx.post(oid, "tasks", {"type": "WASH"}).status_code == 422
    assert ctx.post(oid, "return-to-service", {}).status_code == 422


def test_permissions(ctx):
    assert (
        ctx.client.post(
            "/maintenance-orders", json={"vehicle_id": "bike-1"}, headers=USER
        ).status_code
        == 403
    )
    assert ctx.client.get("/maintenance-orders", headers=USER).status_code == 403
    assert ctx.client.get("/maintenance-orders").status_code == 401
    oid = ctx.create().json()["order_id"]
    assert ctx.post(oid, "withdraw", headers=USER).status_code == 403
    admin = auth_header("root", Role.ADMIN)
    assert ctx.post(oid, "withdraw", headers=admin).status_code == 200


def test_list_filters(ctx):
    ctx.create("bike-1")
    oid2 = ctx.create("bike-2").json()["order_id"]
    ctx.post(oid2, "cancel")
    all_orders = ctx.client.get("/maintenance-orders", headers=STAFF).json()
    assert len(all_orders) == 2
    cancelled = ctx.client.get("/maintenance-orders?status=CANCELLED", headers=STAFF).json()
    assert [o["order_id"] for o in cancelled] == [oid2]
    by_vehicle = ctx.client.get("/maintenance-orders?vehicle_id=bike-1", headers=STAFF).json()
    assert [o["vehicle_id"] for o in by_vehicle] == ["bike-1"]
    assert ctx.client.get("/maintenance-orders?status=RARO", headers=STAFF).status_code == 422


def test_minutes_between_rounds_up():
    start = "2026-12-01T10:00:00+00:00"
    assert minutes_between(start, "2026-12-01T10:00:00+00:00") == 0
    assert minutes_between(start, "2026-12-01T10:00:01+00:00") == 1
    assert minutes_between(start, "2026-12-01T10:45:00+00:00") == 45
    assert minutes_between(None, start) == 0
