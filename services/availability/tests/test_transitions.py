"""Tabla T1–T15 y su traducción a escrituras condicionales en el repositorio."""

import pytest
from moto import mock_aws

from availability import transitions as tr
from availability.repository import AvailabilityRepository, TransitionRejected
from urbanmove_common.testing import create_table

# Pares (desde, hacia) documentados en docs/architecture/estados.md.
DOCUMENTED = {
    (None, tr.AVAILABLE),  # T1
    (tr.AVAILABLE, tr.RESERVED),  # T2
    (tr.RESERVED, tr.AVAILABLE),  # T3
    (tr.RESERVED, tr.LOW_BATTERY),  # T3 con flag
    (tr.RESERVED, tr.IN_USE),  # T4
    (tr.AVAILABLE, tr.IN_USE),  # T5
    (tr.IN_USE, tr.AVAILABLE),  # T6
    (tr.IN_USE, tr.LOW_BATTERY),  # T7
    (tr.AVAILABLE, tr.LOW_BATTERY),  # T8
    (tr.AVAILABLE, tr.WITHDRAWN),  # T9, T10
    (tr.LOW_BATTERY, tr.WITHDRAWN),  # T9
    (tr.READY_FOR_SERVICE, tr.WITHDRAWN),  # T9
    (tr.WITHDRAWN, tr.CHARGING),  # T11
    (tr.WITHDRAWN, tr.REPAIRING),  # T11
    (tr.READY_FOR_SERVICE, tr.CHARGING),  # T11
    (tr.READY_FOR_SERVICE, tr.REPAIRING),  # T11
    (tr.CHARGING, tr.READY_FOR_SERVICE),  # T12
    (tr.REPAIRING, tr.READY_FOR_SERVICE),  # T12
    (tr.READY_FOR_SERVICE, tr.AVAILABLE),  # T13
    (tr.WITHDRAWN, tr.AVAILABLE),  # T14
    # T15: cualquiera salvo RESERVED, IN_USE (y RETIRED, que ya es terminal).
    *(
        (s, tr.RETIRED)
        for s in (
            tr.AVAILABLE,
            tr.LOW_BATTERY,
            tr.WITHDRAWN,
            tr.CHARGING,
            tr.REPAIRING,
            tr.READY_FOR_SERVICE,
        )
    ),
}


def test_table_matches_documentation():
    pairs = set()
    for t in tr.TRANSITIONS:
        sources = t.sources or (None,)
        pairs |= {(s, t.target) for s in sources}
    assert pairs == DOCUMENTED


def test_codes_cover_t1_to_t15():
    assert {t.code for t in tr.TRANSITIONS} == {f"T{i}" for i in range(1, 16)}


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (tr.RESERVED, tr.RESERVED),
        (tr.IN_USE, tr.RESERVED),
        (tr.LOW_BATTERY, tr.RESERVED),
        (tr.LOW_BATTERY, tr.IN_USE),
        (tr.RESERVED, tr.RETIRED),
        (tr.IN_USE, tr.RETIRED),
        (tr.RETIRED, tr.AVAILABLE),
        (tr.CHARGING, tr.AVAILABLE),
        (tr.IN_USE, tr.WITHDRAWN),
    ],
)
def test_invalid_pairs(source, target):
    assert not tr.is_allowed(source, target)


def test_manual_transitions_by_reason():
    assert tr.find_manual(tr.WITHDRAWN, tr.MAINTENANCE).code == "T9"
    assert tr.find_manual(tr.WITHDRAWN, tr.RELOCATION).code == "T10"
    assert tr.find_manual(tr.CHARGING, tr.MAINTENANCE).code == "T11"
    assert tr.find_manual(tr.READY_FOR_SERVICE, tr.MAINTENANCE).code == "T12"
    assert tr.find_manual(tr.AVAILABLE, tr.MAINTENANCE).code == "T13"
    assert tr.find_manual(tr.AVAILABLE, tr.RELOCATION).code == "T14"
    # Solo mantenimiento carga o repara; nadie reserva por /transition.
    assert tr.find_manual(tr.CHARGING, tr.RELOCATION) is None
    assert tr.find_manual(tr.RESERVED, tr.MAINTENANCE) is None
    # La recolocación solo retira vehículos disponibles.
    assert not tr.is_allowed(tr.LOW_BATTERY, tr.WITHDRAWN, reason=tr.RELOCATION)


# ---------------------------------------------------------------------------- repositorio


@pytest.fixture
def repo():
    with mock_aws():
        table = create_table(
            "availability", "vehicle_id", gsis=[("zone-index", "zone_id", "status")]
        )
        yield AvailabilityRepository(table)


def _vehicle(vehicle_id="bike-1", status=tr.AVAILABLE, zone="triana", **extra):
    return {
        "vehicle_id": vehicle_id,
        "vehicle_type": "BIKE",
        "zone_id": zone,
        "status": status,
        "maintenance_flag": False,
        "updated_at": "2026-11-28T00:00:00+00:00",
        **extra,
    }


def test_create_is_conditional(repo):
    assert repo.create(_vehicle()) is True
    assert repo.create(_vehicle(status=tr.RESERVED)) is False
    assert repo.get("bike-1")["status"] == tr.AVAILABLE


def test_apply_returns_before_and_after(repo):
    repo.create(_vehicle())
    before, after = repo.apply(
        "bike-1",
        tr.get("T2"),
        set_fields={"reservation_id": "r1", "reserved_by": "u1"},
    )
    assert before["status"] == tr.AVAILABLE
    assert after["status"] == tr.RESERVED
    assert repo.get("bike-1")["reservation_id"] == "r1"


def test_apply_rejects_wrong_source_with_current_state(repo):
    repo.create(_vehicle(status=tr.LOW_BATTERY))
    with pytest.raises(TransitionRejected) as exc:
        repo.apply("bike-1", tr.get("T2"))
    assert exc.value.current["status"] == tr.LOW_BATTERY


def test_apply_unknown_vehicle(repo):
    with pytest.raises(TransitionRejected) as exc:
        repo.apply("nada", tr.get("T2"))
    assert exc.value.current is None
    # La escritura condicional no debe crear el ítem.
    assert repo.get("nada") is None


def test_apply_extra_condition_and_remove(repo):
    repo.create(_vehicle(status=tr.RESERVED, reservation_id="r1", reserved_by="u1"))
    with pytest.raises(TransitionRejected):
        repo.apply(
            "bike-1",
            tr.get("T3", tr.AVAILABLE),
            condition="#reservation_id = :rid",
            values={":rid": "otra"},
        )
    _, after = repo.apply(
        "bike-1",
        tr.get("T3", tr.AVAILABLE),
        remove=("reservation_id", "reserved_by"),
        condition="#reservation_id = :rid",
        values={":rid": "r1"},
    )
    assert "reservation_id" not in after
    assert "reservation_id" not in repo.get("bike-1")


def test_t14_requires_withdrawn_for_relocation(repo):
    repo.create(_vehicle(status=tr.WITHDRAWN, reason=tr.MAINTENANCE))
    with pytest.raises(TransitionRejected):
        repo.apply("bike-1", tr.get("T14"), set_fields={"zone_id": "vegueta"})
    repo.create(_vehicle("bike-2", status=tr.WITHDRAWN, reason=tr.RELOCATION))
    _, after = repo.apply("bike-2", tr.get("T14"), set_fields={"zone_id": "vegueta"})
    assert after["zone_id"] == "vegueta"


def test_maintenance_flag_only_when_busy(repo):
    repo.create(_vehicle("bike-1", status=tr.RESERVED))
    repo.create(_vehicle("bike-2", status=tr.AVAILABLE))
    assert repo.set_maintenance_flag("bike-1", "BATTERY_LOW") is True
    assert repo.set_maintenance_flag("bike-2", "BATTERY_LOW") is False
    assert repo.get("bike-1")["maintenance_flag"] is True
    assert repo.get("bike-1")["status"] == tr.RESERVED


def test_queries(repo):
    repo.create(_vehicle("bike-1"))
    repo.create(_vehicle("scooter-1", zone="triana") | {"vehicle_type": "SCOOTER"})
    repo.create(_vehicle("bike-2", status=tr.RESERVED))
    repo.create(_vehicle("bike-3", zone="vegueta"))
    assert [v["vehicle_id"] for v in repo.list_available("triana")] == ["bike-1", "scooter-1"]
    assert [v["vehicle_id"] for v in repo.list_available("triana", "SCOOTER")] == ["scooter-1"]
    assert [v["vehicle_id"] for v in repo.list_by_status(tr.RESERVED)] == ["bike-2"]
    assert repo.summary() == {
        "total": 4,
        "by_status": {tr.AVAILABLE: 3, tr.RESERVED: 1},
        "by_zone": {"triana": {tr.AVAILABLE: 2, tr.RESERVED: 1}, "vegueta": {tr.AVAILABLE: 1}},
    }
