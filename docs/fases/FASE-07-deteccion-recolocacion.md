# Fase 07 — Detección de mantenimiento y recolocación

| | |
|---|---|
| **Responsable** | Helen |
| **Fechas** | 2 dic |
| **Rama** | `fase-07-deteccion-recolocacion` |
| **Depende de** | Fase 05 (y estructura de Lambdas de la fase 04) |
| **Bloquea a** | 09, 12 |

## Objetivo

Automatizar la creación de órdenes de mantenimiento (Lambda `maintenance-detector`) e implementar el
servicio `relocation`, que gestiona las órdenes de redistribución de vehículos entre zonas.

## Leer antes

- `docs/fases/README.md`
- `docs/architecture/estados.md` — T10, T14 y **orden de recolocación**
- `docs/architecture/reglas-negocio.md` — umbrales de batería y usos
- `docs/api/endpoints.md` — sección `relocation`
- `docs/events/catalogo.md` — telemetría/incidencias, demanda y recolocación; colas
  `maintenance-detector` y `relocation-events`
- Código de referencia: `lambdas/reservation-expiry/` (estructura, empaquetado, `batchItemFailures`),
  `services/maintenance/` (bloqueo por entidad, llamadas a `transition`)

## Tareas

### 1. Lambda `maintenance-detector`
- Disparada por la cola `maintenance-detector` (`TelemetryReported`, `IncidentReported`).
- Reglas (configurables por entorno, ver `reglas-negocio.md`):
  - `battery_pct < BATTERY_LOW_THRESHOLD` → publicar **`VehicleBatteryLow`**.
  - `uses_since_revision >= USES_BEFORE_REVISION` → **`VehicleMaintenanceRequired`** (`reason=USAGE`).
  - `IncidentReported` con `kind` `BREAKDOWN`/`VANDALISM`/`LOCKED` → **`VehicleMaintenanceRequired`**
    (`reason=INCIDENT`).
- Conservar el `correlation_id` del evento de origen. Duplicados no son un problema (maintenance y
  availability son idempotentes), pero documentarlo.
- Añadir al despliegue local (`scripts/deploy_lambdas_local.sh`) y al job de CI de Lambdas.

### 2. Servicio `relocation` (puerto 8011)
- Tabla `urbanmove-relocation` (clave `order_id`). Orden: `order_id`, `source_zone_id`,
  `target_zone_id`, `vehicle_type`, `quantity`, `origin` (`AUTO`/`MANUAL`), `status`, `assigned_to?`,
  `vehicle_ids[]`, `created_at`, `started_at`, `completed_at`, `delay_min`.
- **Una orden abierta por zona destino** (bloqueo `ZONELOCK#<zona>`).
- **Consumidor** de `relocation-events`: `DemandHotspotDetected` → crear orden `AUTO` (o ignorar si
  ya hay una abierta para esa zona) → `RelocationOrderCreated`.
- Rutas (MAINTENANCE, ver `endpoints.md`):
  | Ruta | Acción | Evento |
  |---|---|---|
  | `POST /relocation-orders` | Orden `MANUAL` | `RelocationOrderCreated` |
  | `POST /{id}/assign` | `ASSIGNED` | `RelocationOrderStatusChanged` |
  | `POST /{id}/start` | Elegir hasta `quantity` vehículos `AVAILABLE` del tipo en la zona origen (`GET /availability`) y pasarlos a `WITHDRAWN` con `reason=RELOCATION` (T10); `IN_PROGRESS` | `RelocationOrderStatusChanged` |
  | `POST /{id}/complete` | Pasar esos vehículos a `AVAILABLE` en la zona destino (T14); `COMPLETED`; calcular `delay_min` desde `created_at` | `RelocationOrderCompleted` |
  | `POST /{id}/cancel` | `CANCELLED` (si estaba `IN_PROGRESS`, devolver los vehículos a origen) | `RelocationOrderStatusChanged` |
- Si `availability` rechaza un vehículo concreto (409: alguien lo reservó entre medias), seguir con
  los demás y registrar cuántos se movieron realmente.

## Criterios de aceptación

- [ ] Tests de la Lambda: cada regla, umbrales en el límite, eventos que no disparan nada.
- [ ] Tests de relocation: ciclo completo, una orden por zona, vehículo que deja de estar disponible.
- [ ] En local: `simulate_telemetry.py` baja la batería → aparece automáticamente una orden en
      `GET :8010/maintenance-orders` y el vehículo pasa a `LOW_BATTERY`.
- [ ] En local: publicar a mano un `DemandHotspotDetected` (ejemplo en el README) → orden de
      recolocación → start → complete → los vehículos aparecen disponibles en la zona destino.
- [ ] `uv run pytest` completo en verde, lint limpio, CI en verde.
