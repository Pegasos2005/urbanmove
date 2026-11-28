# Fase 03 — Inventario y disponibilidad

| | |
|---|---|
| **Responsable** | Helen |
| **Fechas** | 27 – 29 nov |
| **Rama** | `fase-03-inventario-disponibilidad` |
| **Depende de** | Fase 01 |
| **Bloquea a** | 05, 06, 07 (es la ruta crítica del proyecto) |

## Objetivo

Implementar `inventory` (activos y adquisiciones) y `availability` (**único dueño del estado
operativo** de cada vehículo). Al terminar, el flujo registrar → reservar → viajar debe funcionar de
extremo a extremo en local.

## Leer antes

- `docs/fases/README.md` (instrucciones comunes)
- `docs/adr/0001-availability-dueno-del-estado.md` — **imprescindible**
- `docs/architecture/estados.md` — tabla de transiciones T1–T15 y `maintenance_flag`
- `docs/api/endpoints.md` — secciones `inventory` y `availability` (incluye el contrato detallado de `hold`/`start-use`)
- `docs/events/catalogo.md` — eventos de inventario/flota y cola `availability-events`
- Código de referencia: `services/reservations/` (patrón completo), `libs/common/urbanmove_common/clients.py`
  (lo que esperan reservations y rides de availability)

## Tareas

### 1. Servicio `inventory` (puerto 8007)
- Tabla `urbanmove-inventory` (clave `vehicle_id`).
- Rutas con prefijo `/inventory` (ver `endpoints.md`):
  - `POST /inventory/vehicles` (MAINTENANCE): body `type` (`BIKE`/`SCOOTER`), `model`,
    `purchase_date`, `price_eur`, `initial_zone_id`, `vehicle_id` opcional (si no, generar
    `bike-xxxx`/`scooter-xxxx`). Estado administrativo `ACTIVE`. Publica **`VehiclePurchased`**.
  - `GET /inventory/vehicles?type=`, `GET /inventory/vehicles/{id}` (MAINTENANCE).
  - `POST /inventory/vehicles/{id}/retire` (ADMIN): estado `RETIRED`, publica **`VehicleRetired`**.
    409 si ya estaba retirado.
- Opcional: validar `initial_zone_id` con `ZonesClient` (si zones no responde, aceptar y registrar aviso).

### 2. Servicio `availability` (puerto 8008)
- Tabla `urbanmove-availability` (clave `vehicle_id`; GSI `zone-index`: `zone_id` + `status`).
  Ítem: `vehicle_id`, `vehicle_type`, `zone_id`, `status`, `reservation_id?`, `reserved_by?`,
  `ride_id?`, `maintenance_flag`, `reason?`, `updated_at`.
- **Toda transición con una única escritura condicional** sobre el estado actual. Implementar la
  tabla T1–T15 en un módulo `transitions.py` (desde → hacia permitidos) y probarla.
- Cada transición aplicada publica **`VehicleStatusChanged`** (`from_status`, `to_status`, `reason`,
  `zone_id`, `related_id`).
- Rutas:
  - `POST /vehicles/{id}/hold` y `POST /vehicles/{id}/start-use` (SERVICE): **seguir exactamente el
    contrato** de `endpoints.md` (200/404/409 con el body indicado; idempotentes por
    `reservation_id`/`ride_id`).
  - `POST /vehicles/{id}/transition` (SERVICE): body `to`, `reason` (`MAINTENANCE`/`RELOCATION`),
    `related_id`, `zone_id?`. Cubre T9–T14.
  - `GET /availability?zone_id=&type=` (USER): vehículos `AVAILABLE` (consulta al GSI).
  - `GET /availability/summary` (MAINTENANCE): conteo por zona y estado.
  - `GET /vehicles/{id}/status` (USER), `GET /vehicles?status=` (MAINTENANCE).
- **Consumidor** de la cola `availability-events` (patrón `make_handlers`):
  | Evento | Acción |
  |---|---|
  | `VehiclePurchased` | Crear ítem `AVAILABLE` en `initial_zone_id` (T1; condicional `attribute_not_exists`) |
  | `ReservationCancelled`, `ReservationExpired` | `RESERVED → AVAILABLE` solo si `reservation_id` coincide (T3); si `maintenance_flag` → `LOW_BATTERY` |
  | `RideFinished` | `IN_USE → AVAILABLE` en `destination_zone_id` solo si `ride_id` coincide (T6); con flag → `LOW_BATTERY` (T7) |
  | `VehicleBatteryLow`, `VehicleMaintenanceRequired` | `AVAILABLE → LOW_BATTERY` (T8); si está `RESERVED`/`IN_USE`, solo activar `maintenance_flag` |
  | `VehicleRetired` | → `RETIRED` desde cualquier estado salvo `RESERVED`/`IN_USE` (T15) |
- Al volver a `AVAILABLE` por reincorporación (T13) se limpia `maintenance_flag`.

### 3. Semilla de flota
- `scripts/seed_fleet.py`: con el admin local (`admin@urbanmove.es` / `admin12345`), registra ~40
  vehículos (mezcla de bicis y patinetes) repartidos en las 4 zonas vía `POST /inventory/vehicles`.
  Idempotente (no duplica si ya existen).
- Documentar su uso en el README.

### 4. Integración local
Seguir la sección "Integración local" de `docs/fases/README.md` (bootstrap: tablas
`urbanmove-inventory` y `urbanmove-availability` con su GSI; compose; CI; README). Añadir
`CONSUMER_QUEUE: availability-events` a availability.

## Criterios de aceptación

- [x] Tests de `availability`: todas las transiciones válidas de T1–T15 y al menos 5 inválidas (409).
- [x] Test de **concurrencia**: dos `hold` simultáneos (hilos) sobre el mismo vehículo → exactamente un 200.
- [x] `hold`/`start-use` repetidos con el mismo id devuelven 200 (idempotencia).
- [x] Eventos duplicados en el consumidor no cambian el resultado.
- [x] Con `docker compose up`, ejecutar `scripts/seed_fleet.py` y después, con un usuario normal:
      `GET /availability?zone_id=triana` → reservar (`POST :8004/reservations`) → iniciar viaje
      (`POST :8005/rides`) → finalizar en `vegueta` → `GET /vehicles/{id}/status` muestra
      `AVAILABLE` en `vegueta`.
- [x] Tras cancelar una reserva, el vehículo vuelve a `AVAILABLE` (vía evento, en pocos segundos).
- [x] `uv run pytest` completo en verde, lint limpio, CI en verde.
