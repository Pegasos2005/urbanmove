"""Simulación de telemetría para la demo: baja la batería de N vehículos aleatorios.

Uso (con `docker compose up` en marcha y la flota sembrada con `seed_fleet.py`):

    uv run python scripts/simulate_telemetry.py                 # 3 vehículos al 5-15 %
    uv run python scripts/simulate_telemetry.py -n 5 --min 2 --max 10
    uv run python scripts/simulate_telemetry.py --vehicle bike-001 --battery 8

Envía `POST /telemetry/{vehicle_id}` (lectura simulada). `telemetry` publica `TelemetryReported`
y los vehículos aparecen en `GET /telemetry/alerts`. Con `maintenance-detector` desplegado
(fase 07) además se generan `VehicleBatteryLow` y las órdenes de mantenimiento automáticas.

Solo usa la biblioteca estándar. El token del admin vale porque ADMIN pasa cualquier rol.
"""

import argparse
import os
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from seed_fleet import login, request  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--identity-url", default=os.environ.get("IDENTITY_URL", "http://localhost:8002")
    )
    parser.add_argument(
        "--availability-url", default=os.environ.get("AVAILABILITY_URL", "http://localhost:8008")
    )
    parser.add_argument(
        "--telemetry-url", default=os.environ.get("TELEMETRY_URL", "http://localhost:8009")
    )
    parser.add_argument("--email", default=os.environ.get("ADMIN_EMAIL", "admin@urbanmove.es"))
    parser.add_argument("--password", default=os.environ.get("ADMIN_PASSWORD", "admin12345"))
    parser.add_argument("-n", "--count", type=int, default=3, help="vehículos a descargar")
    parser.add_argument("--min", type=float, default=5, help="batería mínima simulada (%%)")
    parser.add_argument("--max", type=float, default=15, help="batería máxima simulada (%%)")
    parser.add_argument("--vehicle", action="append", help="vehículo concreto (repetible)")
    parser.add_argument("--battery", type=float, help="batería exacta en lugar de aleatoria")
    parser.add_argument("--seed", type=int, help="semilla aleatoria (demo reproducible)")
    args = parser.parse_args()

    rng = random.Random(args.seed)
    token = login(args.identity_url, args.email, args.password)

    vehicles = args.vehicle
    if not vehicles:
        code, body = request(
            "GET", f"{args.availability_url}/vehicles?status=AVAILABLE", token=token
        )
        if code != 200:
            sys.exit(f"No se pudo listar la flota ({code}): {body}")
        candidates = [v["vehicle_id"] for v in body]
        if not candidates:
            sys.exit("No hay vehículos AVAILABLE. Ejecuta antes scripts/seed_fleet.py")
        vehicles = rng.sample(candidates, min(args.count, len(candidates)))

    for vehicle_id in vehicles:
        battery = args.battery if args.battery is not None else rng.uniform(args.min, args.max)
        battery = round(max(0.0, min(100.0, battery)), 1)
        code, body = request(
            "POST", f"{args.telemetry_url}/telemetry/{vehicle_id}", {"battery_pct": battery}, token
        )
        if code != 200:
            sys.exit(f"Error enviando lectura de {vehicle_id} ({code}): {body}")
        print(f"{vehicle_id}: batería {body['battery_pct']} %")
    print(f"Lecturas enviadas: {len(vehicles)}. Consulta GET {args.telemetry_url}/telemetry/alerts")


if __name__ == "__main__":
    main()
