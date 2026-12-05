# Contratos de API (resumen)

Contrato detallado de cada servicio: OpenAPI generado por FastAPI en `/docs` y `/openapi.json`
(se exportará a `docs/api/openapi/<servicio>.json` desde el pipeline).

Convenciones comunes:

- Autenticación con `Authorization: Bearer <JWT>` emitido por `identity`. Columna **Rol**: rol mínimo.
  `self` = el propio usuario (o `ADMIN`). `SERVICE` = solo otros servicios o Lambdas (token de rol SERVICE, ver `service_token()`).
- Cabecera `X-Correlation-ID` opcional en la petición; siempre presente en la respuesta.
- Errores con formato `{"detail": "..."}`. Códigos: `400/422` validación, `401` sin token, `403` rol
  insuficiente, `404` no existe, `409` conflicto de estado, `503` dependencia no disponible.
- Todos los servicios exponen `GET /health` (liveness) y `GET /ready` (readiness).
- **Cada servicio tiene prefijos de ruta propios** (en AWS comparten un ALB con enrutado por ruta):
  `/auth` identity · `/profiles` · `/zones` · `/inventory` · `/availability` y `/vehicles` availability ·
  `/telemetry` y `/incidents` telemetry · `/reservations` · `/rides` · `/maintenance-orders` ·
  `/relocation-orders` · `/history` · `/analytics`.

## identity

| Método | Ruta | Rol | Descripción | Respuestas |
|---|---|---|---|---|
| POST | `/auth/register` | público | Alta de usuario final → `UserRegistered` | 201, 409 email duplicado |
| POST | `/auth/login` | público | Devuelve `access_token` (JWT, 1 h) | 200, 401 |
| GET | `/auth/me` | USER | Datos del token actual | 200 |
| POST | `/auth/staff` | ADMIN | Alta de personal `MAINTENANCE`/`ADMIN` | 201 |

## profiles

| Método | Ruta | Rol | Descripción |
|---|---|---|---|
| GET | `/profiles/{user_id}` | self | Consultar perfil |
| PATCH | `/profiles/{user_id}` | self | Actualizar datos y preferencias (`preferred_vehicle_type`, `home_zone_id`) |
| DELETE | `/profiles/{user_id}` | self | Baja lógica |

## zones

| Método | Ruta | Rol | Descripción |
|---|---|---|---|
| GET | `/zones` | público | Listar zonas (`?only_active=true`) |
| GET | `/zones/{zone_id}` | público | Detalle |
| POST | `/zones` | ADMIN | Crear zona (201, 409) |
| PATCH | `/zones/{zone_id}` | ADMIN | Modificar capacidad, aparcamiento, activa |

## inventory

| Método | Ruta | Rol | Descripción |
|---|---|---|---|
| POST | `/inventory/vehicles` | MAINTENANCE | Registrar compra/incorporación → `VehiclePurchased` |
| GET | `/inventory/vehicles` | MAINTENANCE | Listar activos (`?type=`) |
| GET | `/inventory/vehicles/{vehicle_id}` | MAINTENANCE | Detalle del activo |
| POST | `/inventory/vehicles/{vehicle_id}/retire` | ADMIN | Baja definitiva (body opcional `reason`) → `VehicleRetired`. 409 si ya estaba retirado |

## availability

| Método | Ruta | Rol | Descripción |
|---|---|---|---|
| GET | `/availability?zone_id=&type=` | USER, SERVICE | Vehículos `AVAILABLE` en una zona (relocation lo usa para elegir vehículos) |
| GET | `/availability/summary` | MAINTENANCE | Conteo por estado y zona |
| GET | `/vehicles/{vehicle_id}/status` | USER | Estado y zona actual |
| GET | `/vehicles?status=` | MAINTENANCE | Vehículos por estado (p. ej. `LOW_BATTERY`) |
| POST | `/vehicles/{vehicle_id}/hold` | SERVICE | `AVAILABLE → RESERVED` |
| POST | `/vehicles/{vehicle_id}/start-use` | SERVICE | `AVAILABLE → IN_USE` o `RESERVED → IN_USE` |
| POST | `/vehicles/{vehicle_id}/transition` | SERVICE | Transiciones de mantenimiento y recolocación (body: `to`, `reason`, `related_id`, `zone_id?`). 200 / 409 / 422 si la combinación `to`+`reason` no es una de T9–T14 o falta `zone_id` al volver a `AVAILABLE`. Idempotente por `related_id` |

### Contrato de `hold` y `start-use` (lo consumen reservations y rides)

Implementado en el lado cliente por `libs/common/urbanmove_common/clients.py` (`AvailabilityClient`).

```http
POST /vehicles/bike-042/hold
Authorization: Bearer <token rol SERVICE>
X-Correlation-ID: <id>

{"reservation_id": "uuid", "user_id": "uuid"}
```

```http
POST /vehicles/bike-042/start-use

{"ride_id": "uuid", "user_id": "uuid", "reservation_id": "uuid | null"}
```

| Respuesta | Cuándo | Body |
|---|---|---|
| **200** | Transición aplicada (o ya aplicada con el mismo `reservation_id`/`ride_id`: **idempotente**) | `{"vehicle_id", "vehicle_type", "zone_id", "status"}` |
| **404** | El vehículo no existe | `{"detail": "..."}` |
| **409** | Estado incompatible (p. ej. ya `RESERVED` por otra reserva, `LOW_BATTERY`, o `reservation_id` no coincide) | `{"detail": {"message", "status", "zone_id", "vehicle_type"}}`; `message` es `VEHICLE_NOT_AVAILABLE` o `RESERVATION_MISMATCH` |

Reglas de `start-use`:
- Sin `reservation_id`: solo desde `AVAILABLE`.
- Con `reservation_id`: desde `RESERVED` si coincide la reserva **y** el `user_id`; también desde
  `AVAILABLE` (la reserva pudo expirar justo antes y el vehículo seguir libre).

Ambas operaciones deben implementarse con **una única escritura condicional** en DynamoDB
(ADR-0001) para que dos peticiones concurrentes nunca reciban 200 sobre el mismo vehículo.

## telemetry

| Método | Ruta | Rol | Descripción |
|---|---|---|---|
| POST | `/telemetry/{vehicle_id}` | SERVICE | Lectura simulada (batería, posición) → `TelemetryReported` |
| GET | `/telemetry/{vehicle_id}` | MAINTENANCE | Última lectura |
| GET | `/telemetry/alerts` | MAINTENANCE | Batería baja, uso excesivo o incidencias abiertas |
| POST | `/incidents` | USER, MAINTENANCE | Reportar incidencia (body: `vehicle_id`, `kind`, `description?`) → `IncidentReported`. 404 si el vehículo no tiene telemetría |
| GET | `/incidents?vehicle_id=&status=` | MAINTENANCE | Listar incidencias (`OPEN`, `RESOLVED`) |

- `POST /telemetry/{id}` solo cambia los campos enviados (`battery_pct`, `km_total`,
  `uses_since_revision`, `location {lat, lon}`).
- `GET /telemetry/alerts` devuelve `[{vehicle_id, reasons[], battery_pct, uses_since_revision,
  zone_id, open_incidents[]}]` con `reasons` ⊆ `BATTERY_LOW` (< `BATTERY_LOW_THRESHOLD`), `USAGE`
  (≥ `USES_BEFORE_REVISION`) e `INCIDENT`.

## reservations

| Método | Ruta | Rol | Descripción |
|---|---|---|---|
| POST | `/reservations` | USER | Crear (body: `vehicle_id`). 201 `PENDING` / 409 vehículo no disponible o ya hay reserva activa / 503 |
| GET | `/reservations/{id}` | self | Detalle |
| GET | `/reservations?user_id=&status=` | self | Reservas del usuario |
| POST | `/reservations/{id}/confirm` | self | `PENDING → CONFIRMED` |
| POST | `/reservations/{id}/cancel` | self | `→ CANCELLED` |
| POST | `/reservations/{id}/expire` | SERVICE | `→ EXPIRED` si `expires_at <= ahora` (idempotente) |

## rides

| Método | Ruta | Rol | Descripción |
|---|---|---|---|
| POST | `/rides` | USER | Iniciar (body: `vehicle_id`, `reservation_id?`). 201 / 409 / 503 |
| POST | `/rides/{ride_id}/finish` | self | Finalizar (body: `destination_zone_id`, `distance_km?`) → `RideFinished` con `duration_min` y `cost_eur` |
| GET | `/rides/{ride_id}` | self | Detalle |
| GET | `/rides?user_id=&status=` | self | Viajes del usuario |

## maintenance

| Método | Ruta | Rol | Descripción |
|---|---|---|---|
| GET | `/maintenance-orders?status=&vehicle_id=` | MAINTENANCE | Listar órdenes |
| POST | `/maintenance-orders` | MAINTENANCE | Crear orden manual |
| GET | `/maintenance-orders/{id}` | MAINTENANCE | Detalle con tareas |
| POST | `/maintenance-orders/{id}/assign` | MAINTENANCE | Asignar técnico |
| POST | `/maintenance-orders/{id}/withdraw` | MAINTENANCE | Retirar vehículo → `VehicleWithdrawnForMaintenance` |
| POST | `/maintenance-orders/{id}/tasks` | MAINTENANCE | Iniciar tarea (`CHARGE`, `REPAIR`, `INSPECTION`) |
| POST | `/maintenance-orders/{id}/tasks/{task_id}/complete` | MAINTENANCE | Completar tarea |
| POST | `/maintenance-orders/{id}/return-to-service` | MAINTENANCE | Reincorporar (body: `zone_id`) → `VehicleReturnedToService` |
| POST | `/maintenance-orders/{id}/cancel` | MAINTENANCE | Cancelar |

Reglas de `maintenance` (cada paso que cambia el vehículo llama a `availability`
`POST /vehicles/{id}/transition` con `reason=MAINTENANCE` y `related_id=order_id`):

| Ruta | Orden (desde → hasta) | Vehículo | Errores |
|---|---|---|---|
| `POST /maintenance-orders` (body: `vehicle_id`, `reasons[]?`, `notes?`) | → `OPEN` | — | 409 `ORDER_ALREADY_OPEN` (con `order_id`) si el vehículo ya tiene una orden activa |
| `/assign` (body opcional `assigned_to`, por defecto quien llama) | `OPEN`/`ASSIGNED` → `ASSIGNED` | — | 409 |
| `/withdraw` | `OPEN`/`ASSIGNED` → `IN_PROGRESS` | → `WITHDRAWN` (T9) | 409 si availability lo rechaza, 404 vehículo desconocido, 503 |
| `/tasks` (body: `type`) | `IN_PROGRESS`, sin otra tarea en curso | → `CHARGING`/`REPAIRING` (T11) | 409 |
| `/tasks/{task_id}/complete` | tarea en curso | → `READY_FOR_SERVICE` (T12) | 404 tarea, 409 |
| `/return-to-service` (body: `zone_id`) | `IN_PROGRESS` → `COMPLETED` | → `AVAILABLE` (T13) | 409 (p. ej. sin tareas completadas) |
| `/cancel` | `OPEN`/`ASSIGNED` → `CANCELLED` | — | 409 si ya se retiró el vehículo |

## relocation

| Método | Ruta | Rol | Descripción |
|---|---|---|---|
| GET | `/relocation-orders?status=` | MAINTENANCE | Listar órdenes generadas |
| POST | `/relocation-orders` | MAINTENANCE | Crear orden manual |
| GET | `/relocation-orders/{id}` | MAINTENANCE | Detalle |
| POST | `/relocation-orders/{id}/assign` | MAINTENANCE | `→ ASSIGNED` |
| POST | `/relocation-orders/{id}/start` | MAINTENANCE | `→ IN_PROGRESS` (retira vehículos de la zona origen) |
| POST | `/relocation-orders/{id}/complete` | MAINTENANCE | `→ COMPLETED` (vehículos disponibles en la zona destino) |
| POST | `/relocation-orders/{id}/cancel` | MAINTENANCE | `→ CANCELLED` |

Reglas de `relocation` (cada paso que cambia vehículos llama a `availability`
`POST /vehicles/{id}/transition` con `reason=RELOCATION` y `related_id=order_id`):

| Ruta | Orden (desde → hasta) | Vehículos | Errores |
|---|---|---|---|
| `POST /relocation-orders` (body: `source_zone_id`, `target_zone_id`, `vehicle_type`, `quantity` 1–20, `notes?`) | → `CREATED` (`origin=MANUAL`) | — | 409 `ORDER_ALREADY_OPEN` (con `order_id`) si la zona destino ya tiene una orden activa; 422 si origen = destino |
| `/assign` (body opcional `assigned_to`, por defecto quien llama) | `CREATED`/`ASSIGNED` → `ASSIGNED` | — | 409 |
| `/start` | `CREATED`/`ASSIGNED` → `IN_PROGRESS` | hasta `quantity` `AVAILABLE` del tipo en origen → `WITHDRAWN` (T10) | 409 `NO_VEHICLES_AVAILABLE`, 409 si otra petición la está iniciando, 503 |
| `/complete` | `IN_PROGRESS` → `COMPLETED` (`delay_min` desde `created_at`) | → `AVAILABLE` en destino (T14) | 409, 503 (reintento seguro) |
| `/cancel` | `CREATED`/`ASSIGNED`/`IN_PROGRESS` → `CANCELLED` | si estaba `IN_PROGRESS`, → `AVAILABLE` en origen (T14) | 409, 503 |

La orden guarda `vehicle_ids` (retirados), `moved_count`, `rejected_vehicle_ids` (rechazados por
availability), `delivered_vehicle_ids` (entregados en destino) y `returned_vehicle_ids` (devueltos
a origen al cancelar).

## history

| Método | Ruta | Rol | Descripción |
|---|---|---|---|
| GET | `/history/users/{user_id}` | self | Reservas y viajes del usuario (`?type=&from=&to=`) |
| GET | `/history/vehicles/{vehicle_id}` | MAINTENANCE | Línea temporal completa del vehículo |
| GET | `/history/correlation/{correlation_id}` | ADMIN | Todos los eventos de un flujo (diagnóstico) |

## analytics

| Método | Ruta | Rol | Descripción |
|---|---|---|---|
| GET | `/analytics/fleet` | ADMIN | Vehículos por estado, zona y tipo |
| GET | `/analytics/demand?window=1h` | ADMIN | Demanda vs disponibilidad por zona y franja horaria; déficit/exceso |
| GET | `/analytics/reservations` | ADMIN | Reservas por franja, zona y tipo; tasa de expiración |
| GET | `/analytics/rides` | ADMIN | Viajes por franja, origen/destino frecuentes, duración media |
| GET | `/analytics/maintenance` | ADMIN | Órdenes abiertas/en curso/completadas, tiempo fuera de servicio |
| GET | `/analytics/operations` | ADMIN | Órdenes de recolocación y su retraso |
| GET | `/analytics/users` | ADMIN | Usuarios activos por período, top usuarios |
| GET | `/analytics/system-health` | ADMIN | Estado `/health` de los servicios, mensajes en DLQs, errores recientes |
