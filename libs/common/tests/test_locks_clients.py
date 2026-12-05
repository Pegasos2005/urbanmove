import json

import httpx
import pytest
from moto import mock_aws

from urbanmove_common.clients import AvailabilityClient, VehicleNotAvailable
from urbanmove_common.http import ServiceClient
from urbanmove_common.locks import ActiveOperationExists, UserLock, VehicleLock, ZoneLock
from urbanmove_common.testing import create_table


@pytest.fixture
def table():
    with mock_aws():
        yield create_table("things", "thing_id")


def test_user_and_vehicle_locks_use_their_own_prefix(table):
    UserLock(table, "thing_id", lambda _: True).acquire("x", "op-1")
    VehicleLock(table, "thing_id", lambda _: True).acquire("x", "op-2")  # no colisionan
    ZoneLock(table, "thing_id", lambda _: True).acquire("x", "op-3")
    keys = sorted(i["thing_id"] for i in table.scan()["Items"])
    assert keys == ["USERLOCK#x", "VEHICLELOCK#x", "ZONELOCK#x"]


def test_vehicle_lock_blocks_second_operation_and_recovers_finished_one(table):
    active = {"op-1": True}
    lock = VehicleLock(table, "thing_id", lambda op: active.get(op))
    lock.acquire("bike-1", "op-1")
    with pytest.raises(ActiveOperationExists) as exc:
        lock.acquire("bike-1", "op-2")
    assert exc.value.active_id == "op-1"
    active["op-1"] = False  # la operación terminó sin liberar el bloqueo
    lock.acquire("bike-1", "op-2")
    assert table.get_item(Key={"thing_id": "VEHICLELOCK#bike-1"})["Item"]["active_id"] == "op-2"


def _availability(handler) -> AvailabilityClient:
    transport = httpx.MockTransport(handler)
    return AvailabilityClient(
        ServiceClient("availability", "http://availability", "tests", transport=transport)
    )


def test_availability_transition_contract():
    seen = {}

    def handler(request: httpx.Request):
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "vehicle_id": "bike-1",
                "vehicle_type": "BIKE",
                "zone_id": "vegueta",
                "status": "AVAILABLE",
            },
        )

    snapshot = _availability(handler).transition(
        "bike-1", "AVAILABLE", "MAINTENANCE", "mo-1", zone_id="vegueta"
    )
    assert seen["path"] == "/vehicles/bike-1/transition"
    assert seen["body"] == {
        "to": "AVAILABLE",
        "reason": "MAINTENANCE",
        "related_id": "mo-1",
        "zone_id": "vegueta",
    }
    assert (snapshot.status, snapshot.zone_id) == ("AVAILABLE", "vegueta")


def test_availability_transition_conflict():
    def handler(request):
        detail = {"message": "x", "status": "IN_USE", "zone_id": "triana", "vehicle_type": "BIKE"}
        return httpx.Response(409, json={"detail": detail})

    with pytest.raises(VehicleNotAvailable) as exc:
        _availability(handler).transition("bike-1", "WITHDRAWN", "MAINTENANCE", "mo-1")
    assert exc.value.status == "IN_USE"


def test_availability_list_available_contract():
    seen = {}

    def handler(request: httpx.Request):
        seen["path"] = request.url.path
        seen["params"] = dict(request.url.params)
        vehicle = {
            "vehicle_id": "bike-1",
            "vehicle_type": "BIKE",
            "zone_id": "triana",
            "status": "AVAILABLE",
            "updated_at": "2026-12-02T10:00:00+00:00",
        }
        return httpx.Response(200, json=[vehicle])

    vehicles = _availability(handler).list_available("triana", "BIKE")
    assert seen == {"path": "/availability", "params": {"zone_id": "triana", "type": "BIKE"}}
    assert [(v.vehicle_id, v.status) for v in vehicles] == [("bike-1", "AVAILABLE")]


def test_availability_list_available_unexpected_status():
    with pytest.raises(RuntimeError):
        _availability(lambda request: httpx.Response(403)).list_available("triana")
