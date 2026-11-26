# Contratos de API (resumen)

Contrato detallado de cada servicio: OpenAPI generado por FastAPI en `/docs` y `/openapi.json`
(se exportará a `docs/api/openapi/<servicio>.json` desde el pipeline).

Convenciones comunes:

- Autenticación con `Authorization: Bearer <JWT>` emitido por `identity`. Columna **Rol**: rol mínimo.
  `self` = el propio usuario (o `ADMIN`). `internal` = solo otros servicios o Lambdas.
- Cabecera `X-Correlation-ID` opcional en la petición; siempre presente en la respuesta.
- Errores con formato `{"detail": "..."}`. Códigos: `400/422` validación, `401` sin token, `403` rol
  insuficiente, `404` no existe, `409` conflicto de estado, `503` dependencia no disponible.
- Todos los servicios exponen `GET /health` (liveness) y `GET /ready` (readiness).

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
| POST | `/vehicles` | MAINTENANCE | Registrar compra/incorporación → `VehiclePurchased` |
| GET | `/vehicles` | MAINTENANCE | Listar activos (`?type=`) |
| GET | `/vehicles/{vehicle_id}` | MAINTENANCE | Detalle del activo |
| POST | `/vehicles/{vehicle_id}/retire` | ADMIN | Baja definitiva → `VehicleRetired` |

## availability

| Método | Ruta | Rol | Descripción |
|---|---|---|---|
| GET | `/availability?zone_id=&type=` | USER | Vehículos `AVAILABLE` en una zona |
| GET | `/availability/summary` | MAINTENANCE | Conteo por estado y zona |
| GET | `/vehicles/{vehicle_id}/status` | USER | Estado y zona actual |
| GET | `/vehicles?status=` | MAINTENANCE | Vehículos por estado (p. ej. `LOW_BATTERY`) |
| POST | `/vehicles/{vehicle_id}/hold` | internal | `AVAILABLE → RESERVED` (body: `reservation_id`, `user_id`). 200 / **409 si no disponible** |
| POST | `/vehicles/{vehicle_id}/start-use` | internal | `→ IN_USE` (body: `ride_id`, `user_id`, `reservation_id?`). 200 / 409 |
| POST | `/vehicles/{vehicle_id}/transition` | internal | Transiciones de mantenimiento y recolocación (body: `to`, `reason`, `related_id`, `zone_id?`). 200 / 409 |

## telemetry

| Método | Ruta | Rol | Descripción |
|---|---|---|---|
| POST | `/telemetry/{vehicle_id}` | internal | Lectura simulada (batería, posición) → `TelemetryReported` |
| GET | `/telemetry/{vehicle_id}` | MAINTENANCE | Última lectura |
| GET | `/telemetry/alerts` | MAINTENANCE | Batería baja, uso excesivo o incidencias abiertas |
| POST | `/incidents` | USER | Reportar incidencia → `IncidentReported` |
| GET | `/incidents?vehicle_id=&status=` | MAINTENANCE | Listar incidencias |

## reservations

| Método | Ruta | Rol | Descripción |
|---|---|---|---|
| POST | `/reservations` | USER | Crear (body: `vehicle_id`). 201 `PENDING` / 409 vehículo no disponible o ya hay reserva activa / 503 |
| GET | `/reservations/{id}` | self | Detalle |
| GET | `/reservations?user_id=&status=` | self | Reservas del usuario |
| POST | `/reservations/{id}/confirm` | self | `PENDING → CONFIRMED` |
| POST | `/reservations/{id}/cancel` | self | `→ CANCELLED` |
| POST | `/reservations/{id}/expire` | internal | `→ EXPIRED` si `expires_at <= ahora` (idempotente) |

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
