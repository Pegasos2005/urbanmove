"""Cálculo de duración, distancia estimada y coste preliminar (docs/architecture/reglas-negocio.md)."""

import math
import os
from decimal import ROUND_HALF_UP, Decimal

# km por minuto para estimar la distancia si el cliente no la envía (15 y 20 km/h).
AVERAGE_SPEED_KM_PER_MIN = {"BIKE": 0.25, "SCOOTER": 0.33}


def billable_minutes(started_epoch: float, finished_epoch: float) -> int:
    return max(1, math.ceil((finished_epoch - started_epoch) / 60))


def _price(vehicle_type: str, part: str, default: str) -> Decimal:
    return Decimal(os.environ.get(f"PRICE_{vehicle_type}_{part}", default))


def ride_cost(vehicle_type: str, minutes: int) -> Decimal:
    unlock = _price(vehicle_type, "UNLOCK", "0.50")
    per_minute = _price(vehicle_type, "PER_MIN", "0.20" if vehicle_type == "SCOOTER" else "0.10")
    return (unlock + per_minute * minutes).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def estimated_distance_km(vehicle_type: str, minutes: int) -> float:
    return round(AVERAGE_SPEED_KM_PER_MIN.get(vehicle_type, 0.25) * minutes, 2)
