"""Tabla de transiciones del vehículo (T1–T15, docs/architecture/estados.md).

Es la única definición de qué cambios de estado están permitidos. El repositorio la traduce a
una `ConditionExpression` (`status IN (<orígenes>)`) para que cada transición sea una única
escritura condicional en DynamoDB (ADR-0001).
"""

from dataclasses import dataclass

AVAILABLE = "AVAILABLE"
RESERVED = "RESERVED"
IN_USE = "IN_USE"
LOW_BATTERY = "LOW_BATTERY"
WITHDRAWN = "WITHDRAWN"
CHARGING = "CHARGING"
REPAIRING = "REPAIRING"
READY_FOR_SERVICE = "READY_FOR_SERVICE"
RETIRED = "RETIRED"

STATUSES = (
    AVAILABLE,
    RESERVED,
    IN_USE,
    LOW_BATTERY,
    WITHDRAWN,
    CHARGING,
    REPAIRING,
    READY_FOR_SERVICE,
    RETIRED,
)

# Motivos admitidos en POST /vehicles/{id}/transition.
MAINTENANCE = "MAINTENANCE"
RELOCATION = "RELOCATION"
MANUAL_REASONS = (MAINTENANCE, RELOCATION)


@dataclass(frozen=True)
class Transition:
    code: str
    sources: tuple[str, ...]  # vacío = el vehículo aún no existe (T1)
    target: str
    trigger: str
    # Motivo exigido en /transition (solo T9–T14).
    reason: str | None = None
    # T14: el vehículo debe haberse retirado precisamente por recolocación.
    source_reason: str | None = None

    @property
    def manual(self) -> bool:
        return self.reason is not None


TRANSITIONS: tuple[Transition, ...] = (
    Transition("T1", (), AVAILABLE, "VehiclePurchased"),
    Transition("T2", (AVAILABLE,), RESERVED, "hold"),
    Transition("T3", (RESERVED,), AVAILABLE, "ReservationCancelled/ReservationExpired"),
    # T3 con alerta pendiente (maintenance_flag): se libera directamente a LOW_BATTERY.
    Transition("T3", (RESERVED,), LOW_BATTERY, "ReservationCancelled/ReservationExpired + flag"),
    Transition("T4", (RESERVED,), IN_USE, "start-use con reserva"),
    Transition("T5", (AVAILABLE,), IN_USE, "start-use sin reserva"),
    Transition("T6", (IN_USE,), AVAILABLE, "RideFinished"),
    Transition("T7", (IN_USE,), LOW_BATTERY, "RideFinished + flag"),
    Transition("T8", (AVAILABLE,), LOW_BATTERY, "VehicleBatteryLow/VehicleMaintenanceRequired"),
    Transition(
        "T9",
        (AVAILABLE, LOW_BATTERY, READY_FOR_SERVICE),
        WITHDRAWN,
        "transition",
        reason=MAINTENANCE,
    ),
    Transition("T10", (AVAILABLE,), WITHDRAWN, "transition", reason=RELOCATION),
    Transition(
        "T11", (WITHDRAWN, READY_FOR_SERVICE), CHARGING, "inicio de tarea", reason=MAINTENANCE
    ),
    Transition(
        "T11", (WITHDRAWN, READY_FOR_SERVICE), REPAIRING, "inicio de tarea", reason=MAINTENANCE
    ),
    Transition("T12", (CHARGING, REPAIRING), READY_FOR_SERVICE, "fin de tarea", reason=MAINTENANCE),
    Transition("T13", (READY_FOR_SERVICE,), AVAILABLE, "reincorporación", reason=MAINTENANCE),
    Transition(
        "T14",
        (WITHDRAWN,),
        AVAILABLE,
        "fin de recolocación",
        reason=RELOCATION,
        source_reason=RELOCATION,
    ),
    Transition(
        "T15",
        tuple(s for s in STATUSES if s not in (RESERVED, IN_USE, RETIRED)),
        RETIRED,
        "VehicleRetired",
    ),
)


def get(code: str, target: str | None = None) -> Transition:
    """Devuelve la transición `code` (y destino `target` si el código tiene varios)."""
    for t in TRANSITIONS:
        if t.code == code and (target is None or t.target == target):
            return t
    raise KeyError(f"{code}->{target}")


def find_manual(target: str, reason: str) -> Transition | None:
    """Transición de mantenimiento/recolocación (T9–T14) hacia `target` con `reason`."""
    return next(
        (t for t in TRANSITIONS if t.manual and t.target == target and t.reason == reason), None
    )


def is_allowed(source: str | None, target: str, *, reason: str | None = None) -> bool:
    """True si alguna transición de la tabla permite `source -> target`.

    `reason` restringe a las transiciones manuales con ese motivo (para /transition).
    """
    for t in TRANSITIONS:
        if t.target != target:
            continue
        if reason is not None and t.reason != reason:
            continue
        if (source is None and not t.sources) or source in t.sources:
            return True
    return False
