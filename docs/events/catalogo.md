# Catálogo de eventos de dominio

## Envelope común

Todos los eventos se publican en el bus `urbanmove-bus` con `Source = <source>` y
`DetailType = <event_type>`. El `Detail` sigue el esquema [`envelope.schema.json`](envelope.schema.json):

```json
{
  "event_id": "uuid",
  "event_type": "VehicleReserved",
  "schema_version": "1.0",
  "timestamp": "2026-11-26T19:32:16.761194+00:00",
  "source": "urbanmove.reservations",
  "correlation_id": "uuid",
  "data": { }
}
```

- **`event_id`** es la clave de idempotencia: todo consumidor descarta un `event_id` ya procesado.
- **`correlation_id`** se hereda de la petición HTTP (`X-Correlation-ID`) o del evento que lo provocó,
  de modo que un flujo completo (reserva → viaje → historial → Data Lake) comparte el mismo id.
- **Versionado:** cambios compatibles (añadir campos opcionales) mantienen la versión mayor;
  cambios incompatibles suben la versión mayor y se publican ambas versiones durante la transición.

## Eventos

Todos los eventos los consume también **`datalake-ingest`** (regla que captura `source` con prefijo
`urbanmove.`), por lo que no se repite en la columna de consumidores.

### Usuarios

| Evento | Productor | Consumidores | `data` |
|---|---|---|---|
| `UserRegistered` | identity | profiles, history | `user_id`, `email`, `name`, `role` |

### Inventario y flota

| Evento | Productor | Consumidores | `data` |
|---|---|---|---|
| `VehiclePurchased` | inventory | availability, telemetry, history | `vehicle_id`, `type`, `model`, `purchase_date`, `price_eur`, `initial_zone_id` |
| `VehicleRetired` | inventory | availability, history | `vehicle_id`, `reason` |
| `VehicleStatusChanged` | availability | history | `vehicle_id`, `type`, `from_status` (`null` en el alta, T1), `to_status`, `reason`, `zone_id`, `related_id` |

### Reservas

| Evento | Productor | Consumidores | `data` |
|---|---|---|---|
| `VehicleReserved` | reservations | reservation-expiry, history | `reservation_id`, `user_id`, `vehicle_id`, `vehicle_type`, `zone_id`, `expires_at` |
| `ReservationConfirmed` | reservations | reservation-expiry, history | `reservation_id`, `user_id`, `vehicle_id`, `expires_at` |
| `ReservationRejected` | reservations | *(solo analítica)* | `user_id`, `vehicle_id`, `zone_id`, `vehicle_type`, `reason` |
| `ReservationCancelled` | reservations | availability, history | `reservation_id`, `user_id`, `vehicle_id`, `zone_id` |
| `ReservationExpired` | reservations | availability, history | `reservation_id`, `user_id`, `vehicle_id`, `zone_id` |

`ReservationRejected` se emite cuando el vehículo ya no está disponible: es la señal de
**demanda insatisfecha** que usa el mart de demanda.

### Viajes

| Evento | Productor | Consumidores | `data` |
|---|---|---|---|
| `RideStarted` | rides | reservations, history | `ride_id`, `user_id`, `vehicle_id`, `vehicle_type`, `reservation_id?`, `origin_zone_id`, `started_at` |
| `RideFinished` | rides | availability, telemetry, history | `ride_id`, `user_id`, `vehicle_id`, `vehicle_type`, `origin_zone_id`, `destination_zone_id`, `started_at`, `finished_at`, `duration_min`, `distance_km`, `cost_eur`, `zone_validated` |

### Telemetría e incidencias

| Evento | Productor | Consumidores | `data` |
|---|---|---|---|
| `TelemetryReported` | telemetry | maintenance-detector | `vehicle_id`, `battery_pct`, `km_total`, `uses_since_revision`, `location {lat, lon}` (`null` si nunca se ha reportado posición), `vehicle_type?`, `zone_id?` |
| `IncidentReported` | telemetry | maintenance-detector, history | `incident_id`, `vehicle_id`, `kind` (`BREAKDOWN`, `VANDALISM`, `LOCKED`, `MISSING`, `OTHER`), `description`, `reported_by`, `reporter_role` |
| `VehicleBatteryLow` | maintenance-detector | availability, maintenance | `vehicle_id`, `battery_pct`, `threshold` |
| `VehicleMaintenanceRequired` | maintenance-detector | availability, maintenance | `vehicle_id`, `reason` (`USAGE`, `INCIDENT`), `details` |

### Mantenimiento

| Evento | Productor | Consumidores | `data` |
|---|---|---|---|
| `MaintenanceOrderCreated` | maintenance | history | `order_id`, `vehicle_id`, `reasons[]` |
| `VehicleWithdrawnForMaintenance` | maintenance | history | `order_id`, `vehicle_id`, `zone_id` |
| `MaintenanceTaskStarted` | maintenance | history | `order_id`, `vehicle_id`, `task_id`, `task_type` |
| `MaintenanceTaskCompleted` | maintenance | telemetry, history | `order_id`, `vehicle_id`, `task_id`, `task_type`, `duration_min` |
| `VehicleReturnedToService` | maintenance | telemetry, history | `order_id`, `vehicle_id`, `zone_id`, `out_of_service_min` |

`maintenance-detector` no guarda estado: cada lectura bajo el umbral vuelve a publicar la alerta y
un reintento de SQS puede duplicarla. Es seguro porque `maintenance` añade el motivo a la orden
abierta del vehículo y `availability` descarta T8 si el vehículo ya no está `AVAILABLE`. Las
alertas conservan el `correlation_id` del evento de origen. `details` de
`VehicleMaintenanceRequired` es `{uses_since_revision, threshold}` (`USAGE`) o
`{incident_id, kind, description}` (`INCIDENT`, solo `BREAKDOWN`/`VANDALISM`/`LOCKED`).

`telemetry` reacciona a `MaintenanceTaskCompleted` (`CHARGE` → batería 100 %; `INSPECTION`/`REPAIR` →
`uses_since_revision = 0`).
Al recibir `VehicleReturnedToService` marca como `RESOLVED` las incidencias abiertas del vehículo y
publica `TelemetryReported` con el estado actual.

`MaintenanceOrderCreated.reasons[]` toma los valores `BATTERY_LOW`, `USAGE`, `INCIDENT` o `MANUAL`.
Las duraciones (`duration_min`, `out_of_service_min`) son minutos redondeados hacia arriba.

### Demanda y recolocación

| Evento | Productor | Consumidores | `data` |
|---|---|---|---|
| `DemandHotspotDetected` | relocation-planner | relocation | `target_zone_id`, `source_zone_id`, `vehicle_type`, `available`, `demand_last_hour`, `suggested_quantity`, `window_start`, `window_end` |
| `RelocationOrderCreated` | relocation | history | `order_id`, `source_zone_id`, `target_zone_id`, `vehicle_type`, `quantity`, `origin` (`AUTO`, `MANUAL`) |
| `RelocationOrderStatusChanged` | relocation | history | `order_id`, `from_status`, `to_status`, `assigned_to?` |
| `RelocationOrderCompleted` | relocation | history | `order_id`, `vehicle_ids[]`, `source_zone_id`, `target_zone_id`, `delay_min` |

## Reglas de enrutamiento (EventBridge → SQS)

Cada consumidor tiene **una cola y una DLQ propias** y una regla que filtra solo los eventos que le
interesan ([ADR-0002](../adr/0002-eventbridge-sqs-por-consumidor.md)).

| Cola | Patrón (`detail-type`) |
|---|---|
| `profiles-events` | `UserRegistered` |
| `availability-events` | `VehiclePurchased`, `VehicleRetired`, `ReservationCancelled`, `ReservationExpired`, `RideFinished`, `VehicleBatteryLow`, `VehicleMaintenanceRequired` |
| `telemetry-events` | `VehiclePurchased`, `RideFinished`, `MaintenanceTaskCompleted`, `VehicleReturnedToService` |
| `reservations-events` | `RideStarted` |
| `maintenance-events` | `VehicleBatteryLow`, `VehicleMaintenanceRequired` |
| `relocation-events` | `DemandHotspotDetected` |
| `history-events` | todos salvo `TelemetryReported`, `ReservationRejected`, `DemandHotspotDetected` |
| `reservation-expiry` (delay 600 s) | `VehicleReserved`, `ReservationConfirmed` |
| `maintenance-detector` | `TelemetryReported`, `IncidentReported` |
| `datalake-ingest` | `source` con prefijo `urbanmove.` |

Configuración común: `maxReceiveCount = 5`, retención de la DLQ 14 días, *visibility timeout* ≥ 6× el
tiempo máximo de procesamiento.
