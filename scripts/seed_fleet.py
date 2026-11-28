"""Semilla de flota: registra ~40 vehículos repartidos en las 4 zonas vía `POST /inventory/vehicles`.

Uso (con `docker compose up` en marcha):

    uv run python scripts/seed_fleet.py
    uv run python scripts/seed_fleet.py --bikes 10 --scooters 10

Es idempotente: los identificadores son fijos (`bike-001`, `scooter-001`...) y un 409 significa
que el vehículo ya existía, así que ejecutarlo varias veces no duplica nada. `inventory` publica
`VehiclePurchased` y `availability` crea cada vehículo `AVAILABLE` en su zona en pocos segundos.

Solo usa la biblioteca estándar.
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

ZONES = ["triana", "vegueta", "mesa-y-lopez", "las-canteras"]
MODELS = {
    "BIKE": ("Orbea Urban E", 1299.0),
    "SCOOTER": ("Segway Ninebot Max G2", 849.0),
}


def request(method: str, url: str, body: dict | None = None, token: str | None = None):
    """Devuelve (status, json). No lanza excepción en respuestas 4xx."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        try:
            return exc.code, json.loads(payload or b"null")
        except json.JSONDecodeError:
            return exc.code, payload.decode(errors="replace")


def login(identity_url: str, email: str, password: str) -> str:
    code, body = request(
        "POST", f"{identity_url}/auth/login", {"email": email, "password": password}
    )
    if code != 200:
        sys.exit(f"Login fallido ({code}): {body}")
    return body["access_token"]


def fleet(bikes: int, scooters: int) -> list[dict]:
    """Vehículos con id fijo, repartidos por turnos entre las zonas."""
    vehicles = []
    for vehicle_type, count in (("BIKE", bikes), ("SCOOTER", scooters)):
        model, price = MODELS[vehicle_type]
        for n in range(1, count + 1):
            vehicles.append(
                {
                    "vehicle_id": f"{vehicle_type.lower()}-{n:03d}",
                    "type": vehicle_type,
                    "model": model,
                    "purchase_date": "2026-11-01",
                    "price_eur": price,
                    "initial_zone_id": ZONES[(n - 1) % len(ZONES)],
                }
            )
    return vehicles


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--identity-url", default=os.environ.get("IDENTITY_URL", "http://localhost:8002")
    )
    parser.add_argument(
        "--inventory-url", default=os.environ.get("INVENTORY_URL", "http://localhost:8007")
    )
    parser.add_argument("--email", default=os.environ.get("ADMIN_EMAIL", "admin@urbanmove.es"))
    parser.add_argument("--password", default=os.environ.get("ADMIN_PASSWORD", "admin12345"))
    parser.add_argument("--bikes", type=int, default=20)
    parser.add_argument("--scooters", type=int, default=20)
    args = parser.parse_args()

    token = login(args.identity_url, args.email, args.password)
    created = existing = 0
    for vehicle in fleet(args.bikes, args.scooters):
        code, body = request("POST", f"{args.inventory_url}/inventory/vehicles", vehicle, token)
        if code == 201:
            created += 1
        elif code == 409:
            existing += 1
        else:
            sys.exit(f"Error registrando {vehicle['vehicle_id']} ({code}): {body}")
    print(f"Flota: {created} vehículos creados, {existing} ya existían.")


if __name__ == "__main__":
    main()
