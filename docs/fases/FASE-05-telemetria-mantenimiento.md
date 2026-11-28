# Fase 05 — Telemetría, incidencias y mantenimiento

| | |
|---|---|
| **Responsable** | Helen |
| **Fechas** | 30 nov – 1 dic |
| **Rama** | `fase-05-telemetria-mantenimiento` |
| **Depende de** | Fase 03 (`availability` y sus transiciones T9–T13) |
| **Bloquea a** | 07, 12 |

## Objetivo

Implementar `telemetry` (batería, km, usos e incidencias) y `maintenance` (órdenes de mantenimiento
con retirada, tareas y reincorporación), que juntos permiten el **flujo de mantenimiento** de la
demo (enunciado 11.2).

## Leer antes

- `docs/fases/README.md`
- `docs/architecture/estados.md` — vehículo (T9–T13) y **orden de mantenimiento**
- `docs/architecture/reglas-negocio.md` — consumo de batería, umbrales
- `docs/api/endpoints.md` — secciones `telemetry` y `maintenance`
- `docs/events/catalogo.md` — telemetría, incidencias y mantenimiento; colas `telemetry-events`
  y `maintenance-events`
- Código de referencia: `services/reservations/` (bloqueo con `UserLock`), `services/availability/`
  (endpoint `/vehicles/{id}/transition`), `libs/common/urbanmove_common/consumer.py` (`ProcessedEvents`)

## Tareas

### 1. Servicio `telemetry` (puerto 8009)
- Tablas: `urbanmove-telemetry` (clave `vehicle_id`: `battery_pct`, `km_total`,
  `uses_since_revision`, `location`, `updated_at`), `urbanmove-incidents` (clave `incident_id`, GSI
  `vehicle-index`) y `urbanmove-telemetry-processed` (idempotencia).
- **Consumidor** de `telemetry-events` **con `ProcessedEvents`** (restar batería no es idempotente):
  | Evento | Acción |
  |---|---|
  | `VehiclePurchased` | Lectura inicial: batería 100 %, km 0, usos 0 |
  | `RideFinished` | Batería −(min × consumo por tipo), km += `distance_km`, usos +1 → publicar `TelemetryReported` |
  | `MaintenanceTaskCompleted` | `CHARGE` → batería 100 %; `REPAIR`/`INSPECTION` → usos 0 → `TelemetryReported` |
  | `VehicleReturnedToService` | Publicar `TelemetryReported` con el estado actual |
- Rutas (ver `endpoints.md`): `POST /telemetry/{id}` (SERVICE, lectura simulada → `TelemetryReported`),
  `GET /telemetry/{id}`, `GET /telemetry/alerts` (batería < umbral, usos ≥ umbral, incidencias
  abiertas), `POST /incidents` (USER o MAINTENANCE → `IncidentReported`), `GET /incidents`.
- `scripts/simulate_telemetry.py`: baja la batería de N vehículos aleatorios para la demo.

### 2. Servicio `maintenance` (puerto 8010)
- Tabla `urbanmove-maintenance` (clave `order_id`; GSI `vehicle-index`: `vehicle_id` + `created_at`).
  Orden: `order_id`, `vehicle_id`, `status`, `reasons[]`, `assigned_to?`, `tasks[]`
  (`task_id`, `type`, `started_at`, `completed_at?`), `zone_id?`, fechas, `withdrawn_at`,
  `returned_at`.
- **Una orden abierta por vehículo**: bloqueo por vehículo con el mismo patrón que
  `urbanmove_common.locks.UserLock` (generalizarlo si hace falta para usar prefijo `VEHICLELOCK#`).
  Si llega otra alerta del mismo vehículo, añadir el motivo a la orden existente.
- **Consumidor** de `maintenance-events`: `VehicleBatteryLow` y `VehicleMaintenanceRequired` → crear
  orden `OPEN` (o añadir motivo) → `MaintenanceOrderCreated`.
- Rutas (MAINTENANCE), cada una llama a `availability` `POST /vehicles/{id}/transition` cuando
  cambia el estado del vehículo y solo avanza la orden si devuelve 200 (409 → 409 al cliente):
  | Ruta | Vehículo | Orden | Evento |
  |---|---|---|---|
  | `POST /maintenance-orders` | — | `OPEN` | `MaintenanceOrderCreated` |
  | `POST /{id}/assign` | — | `ASSIGNED` | — |
  | `POST /{id}/withdraw` | → `WITHDRAWN` (T9) | `IN_PROGRESS` | `VehicleWithdrawnForMaintenance` |
  | `POST /{id}/tasks` (`CHARGE`/`REPAIR`/`INSPECTION`) | → `CHARGING`/`REPAIRING` (T11) | — | `MaintenanceTaskStarted` |
  | `POST /{id}/tasks/{task_id}/complete` | → `READY_FOR_SERVICE` (T12) | — | `MaintenanceTaskCompleted` |
  | `POST /{id}/return-to-service` (`zone_id`) | → `AVAILABLE` (T13) | `COMPLETED` | `VehicleReturnedToService` (con `out_of_service_min`) |
  | `POST /{id}/cancel` | — | `CANCELLED` | — |
- Añadir a `libs/common/urbanmove_common/clients.py` un método `transition(...)` en
  `AvailabilityClient` (no duplicar el cliente HTTP).

### 3. Integración local
Seguir "Integración local" de `docs/fases/README.md`.

## Criterios de aceptación

- [ ] Tests de telemetry: cada evento, idempotencia de `RideFinished` duplicado (batería solo baja una vez).
- [ ] Tests de maintenance: ciclo completo, una orden por vehículo, 409 si availability rechaza,
      eventos publicados en cada paso.
- [ ] En local: viaje largo o `simulate_telemetry.py` → `GET /telemetry/alerts` muestra el vehículo;
      crear orden manual → withdraw → tarea CHARGE → completar → return-to-service → el vehículo
      vuelve a `AVAILABLE` y `GET /telemetry/{id}` muestra batería 100 %.
- [ ] `GET :8006/history/vehicles/{id}` (como MAINTENANCE) muestra todo el ciclo.
- [ ] `uv run pytest` completo en verde, lint limpio, CI en verde.
