import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from availability import transitions as tr
from availability.main import app, get_publisher, get_repository, make_handlers
from availability.repository import AvailabilityRepository
from urbanmove_common.auth import Role
from urbanmove_common.events import build_event
from urbanmove_common.testing import FakePublisher, auth_header, create_table

SERVICE = auth_header("service:test", Role.SERVICE)
STAFF = auth_header("tec-1", Role.MAINTENANCE)
USER = auth_header("u1")


class Ctx:
    def __init__(self, client, repo, publisher) -> None:
        self.client = client
        self.repo = repo
        self.publisher = publisher
        self.handlers = make_handlers(repo, publisher)

    def emit(self, event_type: str, **data):
        event = build_event(event_type, "test", data)
        self.handlers[event_type](event)
        return event

    def replay(self, event):
        self.handlers[event["event_type"]](event)

    def buy(self, vehicle_id="bike-1", zone="triana", vtype="BIKE"):
        self.emit("VehiclePurchased", vehicle_id=vehicle_id, type=vtype, initial_zone_id=zone)

    def status(self, vehicle_id="bike-1") -> str:
        return self.repo.get(vehicle_id)["status"]

    def hold(self, vehicle_id="bike-1", reservation_id="r1", user_id="u1"):
        return self.client.post(
            f"/vehicles/{vehicle_id}/hold",
            json={"reservation_id": reservation_id, "user_id": user_id},
            headers=SERVICE,
        )

    def start(self, vehicle_id="bike-1", ride_id="ride-1", user_id="u1", reservation_id=None):
        body = {"ride_id": ride_id, "user_id": user_id}
        if reservation_id:
            body["reservation_id"] = reservation_id
        return self.client.post(f"/vehicles/{vehicle_id}/start-use", json=body, headers=SERVICE)

    def move(self, to, reason=tr.MAINTENANCE, related_id="mo-1", zone_id=None, vehicle_id="bike-1"):
        body = {"to": to, "reason": reason, "related_id": related_id}
        if zone_id:
            body["zone_id"] = zone_id
        return self.client.post(f"/vehicles/{vehicle_id}/transition", json=body, headers=SERVICE)

    def changes(self):
        return [
            (e["data"]["from_status"], e["data"]["to_status"])
            for e in self.publisher.events
            if e["event_type"] == "VehicleStatusChanged"
        ]


@pytest.fixture
def ctx():
    with mock_aws():
        table = create_table(
            "availability", "vehicle_id", gsis=[("zone-index", "zone_id", "status")]
        )
        repo = AvailabilityRepository(table)
        publisher = FakePublisher()
        app.dependency_overrides[get_repository] = lambda: repo
        app.dependency_overrides[get_publisher] = lambda: publisher
        yield Ctx(TestClient(app), repo, publisher)
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------- T1


def test_t1_vehicle_purchased_creates_available(ctx):
    ctx.buy()
    item = ctx.repo.get("bike-1")
    assert item["status"] == tr.AVAILABLE
    assert item["zone_id"] == "triana"
    assert item["maintenance_flag"] is False
    event = ctx.publisher.last("VehicleStatusChanged")
    assert event["data"] == {
        "vehicle_id": "bike-1",
        "type": "BIKE",
        "from_status": None,
        "to_status": tr.AVAILABLE,
        "reason": "PURCHASE",
        "zone_id": "triana",
        "related_id": None,
    }
    assert event["source"] == "urbanmove.availability"


def test_t1_duplicate_purchase_is_noop(ctx):
    event = ctx.emit("VehiclePurchased", vehicle_id="bike-1", type="BIKE", initial_zone_id="triana")
    ctx.hold()
    ctx.replay(event)
    assert ctx.status() == tr.RESERVED
    assert ctx.changes() == [(None, tr.AVAILABLE), (tr.AVAILABLE, tr.RESERVED)]


# ---------------------------------------------------------------------------- T2 hold


def test_t2_hold(ctx):
    ctx.buy()
    resp = ctx.hold()
    assert resp.status_code == 200
    assert resp.json() == {
        "vehicle_id": "bike-1",
        "vehicle_type": "BIKE",
        "zone_id": "triana",
        "status": tr.RESERVED,
    }
    item = ctx.repo.get("bike-1")
    assert item["reservation_id"] == "r1"
    assert item["reserved_by"] == "u1"
    assert ctx.publisher.last("VehicleStatusChanged")["data"]["related_id"] == "r1"


def test_hold_is_idempotent_by_reservation_id(ctx):
    ctx.buy()
    assert ctx.hold().status_code == 200
    again = ctx.hold()
    assert again.status_code == 200
    assert again.json()["status"] == tr.RESERVED
    assert ctx.changes().count((tr.AVAILABLE, tr.RESERVED)) == 1


def test_hold_by_other_reservation_is_409_with_contract_body(ctx):
    ctx.buy()
    ctx.hold(reservation_id="r1")
    resp = ctx.hold(reservation_id="r2", user_id="u2")
    assert resp.status_code == 409
    assert resp.json() == {
        "detail": {
            "message": "VEHICLE_NOT_AVAILABLE",
            "status": tr.RESERVED,
            "zone_id": "triana",
            "vehicle_type": "BIKE",
        }
    }


def test_hold_unknown_vehicle_is_404(ctx):
    resp = ctx.hold("fantasma")
    assert resp.status_code == 404
    assert ctx.repo.get("fantasma") is None


def test_concurrent_holds_only_one_wins(ctx):
    """Dos `hold` simultáneos sobre el mismo vehículo: exactamente un 200 (ADR-0001)."""
    rounds = 10
    for i in range(rounds):
        ctx.buy(f"bike-{i}")
    for i in range(rounds):
        barrier = threading.Barrier(2)

        def attempt(n, vehicle=f"bike-{i}", barrier=barrier):
            barrier.wait()
            return ctx.hold(vehicle, reservation_id=f"r-{n}", user_id=f"u-{n}").status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            codes = sorted(pool.map(attempt, [1, 2]))
        assert codes == [200, 409], f"bike-{i}: {codes}"


# ---------------------------------------------------------------------------- T3


@pytest.mark.parametrize("event_type", ["ReservationCancelled", "ReservationExpired"])
def test_t3_reservation_end_releases_vehicle(ctx, event_type):
    ctx.buy()
    ctx.hold()
    event = ctx.emit(event_type, reservation_id="r1", vehicle_id="bike-1", user_id="u1")
    item = ctx.repo.get("bike-1")
    assert item["status"] == tr.AVAILABLE
    assert "reservation_id" not in item
    # Evento duplicado: no cambia nada ni publica de nuevo.
    ctx.replay(event)
    assert ctx.changes() == [
        (None, tr.AVAILABLE),
        (tr.AVAILABLE, tr.RESERVED),
        (tr.RESERVED, tr.AVAILABLE),
    ]


def test_t3_ignores_other_reservation(ctx):
    ctx.buy()
    ctx.hold(reservation_id="r2")
    ctx.emit("ReservationCancelled", reservation_id="r1", vehicle_id="bike-1")
    assert ctx.status() == tr.RESERVED


def test_t3_late_cancel_after_ride_started_is_ignored(ctx):
    ctx.buy()
    ctx.hold()
    ctx.start(reservation_id="r1")
    ctx.emit("ReservationExpired", reservation_id="r1", vehicle_id="bike-1")
    assert ctx.status() == tr.IN_USE


def test_t3_with_pending_alert_goes_to_low_battery(ctx):
    ctx.buy()
    ctx.hold()
    ctx.emit("VehicleBatteryLow", vehicle_id="bike-1", battery_pct=15, threshold=20)
    assert ctx.status() == tr.RESERVED  # no se interrumpe al usuario
    assert ctx.repo.get("bike-1")["maintenance_flag"] is True
    ctx.emit("ReservationCancelled", reservation_id="r1", vehicle_id="bike-1")
    assert ctx.status() == tr.LOW_BATTERY


def test_compensation_cancel_releases_hold(ctx):
    ctx.buy()
    ctx.hold()
    ctx.emit(
        "ReservationCancelled", reservation_id="r1", vehicle_id="bike-1", reason="COMPENSATION"
    )
    assert ctx.status() == tr.AVAILABLE


# ---------------------------------------------------------------------------- T4/T5 start-use


def test_t4_start_use_with_reservation(ctx):
    ctx.buy()
    ctx.hold()
    resp = ctx.start(reservation_id="r1")
    assert resp.status_code == 200
    assert resp.json()["status"] == tr.IN_USE
    item = ctx.repo.get("bike-1")
    assert item["ride_id"] == "ride-1"
    assert "reservation_id" not in item


def test_t5_start_use_without_reservation(ctx):
    ctx.buy()
    assert ctx.start().json()["status"] == tr.IN_USE


def test_t5_start_use_with_expired_reservation_and_vehicle_free(ctx):
    ctx.buy()
    assert ctx.start(reservation_id="caducada").status_code == 200


def test_start_use_is_idempotent_by_ride_id(ctx):
    ctx.buy()
    assert ctx.start().status_code == 200
    assert ctx.start().status_code == 200
    assert ctx.start(ride_id="ride-2", user_id="u2").status_code == 409
    assert ctx.changes().count((tr.AVAILABLE, tr.IN_USE)) == 1


def test_start_use_reservation_mismatch_is_409(ctx):
    ctx.buy()
    ctx.hold(reservation_id="r1", user_id="u1")
    other_reservation = ctx.start(reservation_id="r2")
    assert other_reservation.status_code == 409
    assert other_reservation.json()["detail"]["message"] == "RESERVATION_MISMATCH"
    other_user = ctx.start(reservation_id="r1", user_id="u2")
    assert other_user.status_code == 409
    # Sin reserva no se puede coger un vehículo reservado por otro.
    assert ctx.start(user_id="u2").status_code == 409
    assert ctx.status() == tr.RESERVED


def test_start_use_unknown_is_404(ctx):
    assert ctx.start("fantasma").status_code == 404


# ---------------------------------------------------------------------------- T6/T7


def test_t6_ride_finished_moves_vehicle_to_destination(ctx):
    ctx.buy()
    ctx.start()
    event = ctx.emit(
        "RideFinished", ride_id="ride-1", vehicle_id="bike-1", destination_zone_id="vegueta"
    )
    item = ctx.repo.get("bike-1")
    assert (item["status"], item["zone_id"]) == (tr.AVAILABLE, "vegueta")
    assert "ride_id" not in item
    assert ctx.publisher.last("VehicleStatusChanged")["data"]["zone_id"] == "vegueta"
    ctx.replay(event)
    assert ctx.changes().count((tr.IN_USE, tr.AVAILABLE)) == 1


def test_t6_ignores_other_ride(ctx):
    ctx.buy()
    ctx.start(ride_id="ride-2")
    ctx.emit("RideFinished", ride_id="ride-1", vehicle_id="bike-1", destination_zone_id="vegueta")
    assert ctx.status() == tr.IN_USE


def test_t7_ride_finished_with_alert_goes_to_low_battery(ctx):
    ctx.buy()
    ctx.start()
    ctx.emit("VehicleMaintenanceRequired", vehicle_id="bike-1", reason="USAGE", details={})
    ctx.emit("RideFinished", ride_id="ride-1", vehicle_id="bike-1", destination_zone_id="vegueta")
    item = ctx.repo.get("bike-1")
    assert (item["status"], item["zone_id"]) == (tr.LOW_BATTERY, "vegueta")


# ---------------------------------------------------------------------------- T8


@pytest.mark.parametrize("event_type", ["VehicleBatteryLow", "VehicleMaintenanceRequired"])
def test_t8_alert_on_available(ctx, event_type):
    ctx.buy()
    event = ctx.emit(event_type, vehicle_id="bike-1")
    assert ctx.status() == tr.LOW_BATTERY
    ctx.replay(event)
    assert ctx.changes().count((tr.AVAILABLE, tr.LOW_BATTERY)) == 1
    # LOW_BATTERY no es reservable.
    assert ctx.hold().status_code == 409


def test_alert_on_unknown_or_in_maintenance_is_ignored(ctx):
    ctx.emit("VehicleBatteryLow", vehicle_id="fantasma")
    ctx.buy()
    ctx.move(tr.WITHDRAWN)
    ctx.emit("VehicleBatteryLow", vehicle_id="bike-1")
    assert ctx.status() == tr.WITHDRAWN


# ---------------------------------------------------------------------------- T9–T14


def test_maintenance_cycle_t9_t11_t12_t13(ctx):
    ctx.buy()
    ctx.emit("VehicleBatteryLow", vehicle_id="bike-1")
    assert ctx.move(tr.WITHDRAWN).json()["status"] == tr.WITHDRAWN  # T9 desde LOW_BATTERY
    assert ctx.move(tr.CHARGING).json()["status"] == tr.CHARGING  # T11
    assert ctx.move(tr.READY_FOR_SERVICE).json()["status"] == tr.READY_FOR_SERVICE  # T12
    assert ctx.move(tr.REPAIRING).json()["status"] == tr.REPAIRING  # T11 desde READY
    assert ctx.move(tr.READY_FOR_SERVICE).json()["status"] == tr.READY_FOR_SERVICE  # T12
    resp = ctx.move(tr.AVAILABLE, zone_id="vegueta")  # T13
    assert resp.status_code == 200
    body = resp.json()
    assert (body["status"], body["zone_id"], body["maintenance_flag"]) == (
        tr.AVAILABLE,
        "vegueta",
        False,
    )
    assert ctx.changes()[-1] == (tr.READY_FOR_SERVICE, tr.AVAILABLE)
    assert ctx.publisher.last("VehicleStatusChanged")["data"]["related_id"] == "mo-1"


@pytest.mark.parametrize("source", [tr.AVAILABLE, tr.READY_FOR_SERVICE])
def test_t9_withdraw_for_maintenance_from(ctx, source):
    ctx.buy()
    if source == tr.READY_FOR_SERVICE:
        ctx.move(tr.WITHDRAWN, related_id="mo-0")
        ctx.move(tr.CHARGING, related_id="mo-0")
        ctx.move(tr.READY_FOR_SERVICE, related_id="mo-0")
    assert ctx.move(tr.WITHDRAWN).status_code == 200


def test_relocation_t10_t14(ctx):
    ctx.buy()
    assert ctx.move(tr.WITHDRAWN, tr.RELOCATION, "ro-1").status_code == 200  # T10
    resp = ctx.move(tr.AVAILABLE, tr.RELOCATION, "ro-1", zone_id="las-canteras")  # T14
    assert resp.status_code == 200
    assert (resp.json()["status"], resp.json()["zone_id"]) == (tr.AVAILABLE, "las-canteras")


def test_transition_is_idempotent_by_related_id(ctx):
    ctx.buy()
    assert ctx.move(tr.WITHDRAWN).status_code == 200
    assert ctx.move(tr.WITHDRAWN).status_code == 200
    assert ctx.changes().count((tr.AVAILABLE, tr.WITHDRAWN)) == 1
    # Otra orden distinta sobre un vehículo ya retirado sí es un conflicto.
    assert ctx.move(tr.WITHDRAWN, related_id="mo-2").status_code == 409


def test_invalid_transitions_are_409(ctx):
    ctx.buy()
    assert ctx.move(tr.CHARGING).status_code == 409  # AVAILABLE -> CHARGING
    assert ctx.move(tr.READY_FOR_SERVICE).status_code == 409  # AVAILABLE -> READY
    ctx.move(tr.WITHDRAWN)  # retirada por mantenimiento
    # T14 exige que se retirara por recolocación.
    assert ctx.move(tr.AVAILABLE, tr.RELOCATION, "ro-1", zone_id="triana").status_code == 409
    # WITHDRAWN -> AVAILABLE por mantenimiento no existe (hay que pasar por READY_FOR_SERVICE).
    assert ctx.move(tr.AVAILABLE, zone_id="triana").status_code == 409
    ctx.buy("bike-2")
    ctx.emit("VehicleBatteryLow", vehicle_id="bike-2")
    # La recolocación solo retira vehículos AVAILABLE.
    resp = ctx.move(tr.WITHDRAWN, tr.RELOCATION, "ro-1", vehicle_id="bike-2")
    assert resp.status_code == 409
    assert resp.json()["detail"]["status"] == tr.LOW_BATTERY
    ctx.buy("bike-3")
    ctx.start("bike-3")
    # No se retira un vehículo en uso.
    assert ctx.move(tr.WITHDRAWN, vehicle_id="bike-3").status_code == 409
    assert ctx.move(tr.WITHDRAWN, vehicle_id="fantasma").status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {"to": tr.CHARGING, "reason": tr.RELOCATION, "related_id": "x"},  # sin transición
        {"to": tr.AVAILABLE, "reason": tr.MAINTENANCE, "related_id": "x"},  # falta zone_id
        {"to": tr.RESERVED, "reason": tr.MAINTENANCE, "related_id": "x"},
        {"to": tr.WITHDRAWN, "reason": "CAPRICHO", "related_id": "x"},
        {"to": tr.WITHDRAWN, "reason": tr.MAINTENANCE},
    ],
)
def test_transition_validation(ctx, body):
    ctx.buy()
    resp = ctx.client.post("/vehicles/bike-1/transition", json=body, headers=SERVICE)
    assert resp.status_code == 422


# ---------------------------------------------------------------------------- T15


@pytest.mark.parametrize(
    "steps",
    [
        [],
        [("alert",)],
        [(tr.WITHDRAWN,)],
        [(tr.WITHDRAWN,), (tr.CHARGING,)],
        [(tr.WITHDRAWN,), (tr.REPAIRING,)],
        [(tr.WITHDRAWN,), (tr.CHARGING,), (tr.READY_FOR_SERVICE,)],
    ],
)
def test_t15_retire_from_allowed_states(ctx, steps):
    ctx.buy()
    for (step,) in steps:
        if step == "alert":
            ctx.emit("VehicleBatteryLow", vehicle_id="bike-1")
        else:
            assert ctx.move(step).status_code == 200
    event = ctx.emit("VehicleRetired", vehicle_id="bike-1", reason="END_OF_LIFE")
    assert ctx.status() == tr.RETIRED
    ctx.replay(event)
    assert ctx.changes().count((ctx.changes()[-1][0], tr.RETIRED)) == 1
    assert ctx.hold().status_code == 409


def test_t15_not_while_reserved_or_in_use(ctx):
    ctx.buy("bike-1")
    ctx.buy("bike-2")
    ctx.hold("bike-1")
    ctx.start("bike-2")
    ctx.emit("VehicleRetired", vehicle_id="bike-1", reason="X")
    ctx.emit("VehicleRetired", vehicle_id="bike-2", reason="X")
    assert ctx.status("bike-1") == tr.RESERVED
    assert ctx.status("bike-2") == tr.IN_USE


# ---------------------------------------------------------------------------- consultas


def test_list_available_by_zone_and_type(ctx):
    ctx.buy("bike-1")
    ctx.buy("scooter-1", vtype="SCOOTER")
    ctx.buy("bike-2")
    ctx.buy("bike-3", zone="vegueta")
    ctx.hold("bike-2")
    resp = ctx.client.get("/availability?zone_id=triana", headers=USER)
    assert [v["vehicle_id"] for v in resp.json()] == ["bike-1", "scooter-1"]
    resp = ctx.client.get("/availability?zone_id=triana&type=SCOOTER", headers=USER)
    assert [v["vehicle_id"] for v in resp.json()] == ["scooter-1"]
    # relocation lo consulta con token de servicio.
    resp = ctx.client.get("/availability?zone_id=triana&type=BIKE", headers=SERVICE)
    assert [v["vehicle_id"] for v in resp.json()] == ["bike-1"]
    assert ctx.client.get("/availability", headers=USER).status_code == 422
    assert ctx.client.get("/availability?zone_id=triana&type=CAR", headers=USER).status_code == 422
    assert ctx.client.get("/availability?zone_id=triana").status_code == 401


def test_summary(ctx):
    ctx.buy("bike-1")
    ctx.buy("bike-2")
    ctx.buy("bike-3", zone="vegueta")
    ctx.hold("bike-2")
    resp = ctx.client.get("/availability/summary", headers=STAFF)
    assert resp.json() == {
        "total": 3,
        "by_status": {tr.AVAILABLE: 2, tr.RESERVED: 1},
        "by_zone": {"triana": {tr.AVAILABLE: 1, tr.RESERVED: 1}, "vegueta": {tr.AVAILABLE: 1}},
    }
    assert ctx.client.get("/availability/summary", headers=USER).status_code == 403


def test_vehicle_status_and_list_by_status(ctx):
    ctx.buy("bike-1")
    ctx.buy("bike-2")
    ctx.emit("VehicleBatteryLow", vehicle_id="bike-2")
    status = ctx.client.get("/vehicles/bike-1/status", headers=USER).json()
    assert (status["status"], status["zone_id"]) == (tr.AVAILABLE, "triana")
    assert "reservation_id" not in status  # el usuario no ve datos internos
    assert ctx.client.get("/vehicles/nada/status", headers=USER).status_code == 404
    low = ctx.client.get("/vehicles?status=LOW_BATTERY", headers=STAFF).json()
    assert [v["vehicle_id"] for v in low] == ["bike-2"]
    assert low[0]["maintenance_flag"] is True
    assert len(ctx.client.get("/vehicles", headers=STAFF).json()) == 2
    assert ctx.client.get("/vehicles?status=ROTO", headers=STAFF).status_code == 422
    assert ctx.client.get("/vehicles", headers=USER).status_code == 403


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("post", "/vehicles/bike-1/hold", {"reservation_id": "r", "user_id": "u"}),
        ("post", "/vehicles/bike-1/start-use", {"ride_id": "r", "user_id": "u"}),
        (
            "post",
            "/vehicles/bike-1/transition",
            {"to": "WITHDRAWN", "reason": "MAINTENANCE", "related_id": "x"},
        ),
    ],
)
def test_internal_routes_require_service_role(ctx, method, path, body):
    ctx.buy()
    for headers in (USER, STAFF):
        assert getattr(ctx.client, method)(path, json=body, headers=headers).status_code == 403
    assert getattr(ctx.client, method)(path, json=body).status_code == 401
    assert ctx.status() == tr.AVAILABLE
