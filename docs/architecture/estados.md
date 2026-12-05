# Ciclos de vida y transiciones de estado

## Vehículo (dueño: `availability`)

`availability` es el **único servicio que escribe el estado operativo** de un vehículo
([ADR-0001](../adr/0001-availability-dueno-del-estado.md)). Toda transición se aplica con una
escritura condicional en DynamoDB (`ConditionExpression` sobre el estado actual), por lo que dos
peticiones concurrentes nunca pueden aplicar transiciones incompatibles.

```mermaid
stateDiagram-v2
  [*] --> AVAILABLE: VehiclePurchased
  AVAILABLE --> RESERVED: hold (reservations)
  RESERVED --> AVAILABLE: ReservationCancelled / ReservationExpired
  RESERVED --> IN_USE: start-use con reserva (rides)
  AVAILABLE --> IN_USE: start-use sin reserva (rides)
  IN_USE --> AVAILABLE: RideFinished
  IN_USE --> LOW_BATTERY: RideFinished con alerta pendiente
  AVAILABLE --> LOW_BATTERY: VehicleBatteryLow / VehicleMaintenanceRequired
  AVAILABLE --> WITHDRAWN: retirada (maintenance / relocation)
  LOW_BATTERY --> WITHDRAWN: retirada (maintenance)
  READY_FOR_SERVICE --> WITHDRAWN: retirada (maintenance)
  WITHDRAWN --> CHARGING: inicio tarea recarga
  WITHDRAWN --> REPAIRING: inicio tarea reparación
  READY_FOR_SERVICE --> CHARGING: nueva tarea
  READY_FOR_SERVICE --> REPAIRING: nueva tarea
  CHARGING --> READY_FOR_SERVICE: tarea completada
  REPAIRING --> READY_FOR_SERVICE: tarea completada
  READY_FOR_SERVICE --> AVAILABLE: VehicleReturnedToService
  WITHDRAWN --> AVAILABLE: RelocationOrderCompleted (zona destino)
  AVAILABLE --> RETIRED: VehicleRetired
  LOW_BATTERY --> RETIRED: VehicleRetired
  WITHDRAWN --> RETIRED: VehicleRetired
  READY_FOR_SERVICE --> RETIRED: VehicleRetired
  RETIRED --> [*]
```

### Tabla de transiciones

| # | Desde | Hacia | Disparador | Tipo | Quién lo solicita |
|---|---|---|---|---|---|
| T1 | — | `AVAILABLE` | `VehiclePurchased` | evento | inventory |
| T2 | `AVAILABLE` | `RESERVED` | `POST /vehicles/{id}/hold` | síncrono | reservations |
| T3 | `RESERVED` | `AVAILABLE` | `ReservationCancelled`, `ReservationExpired` | evento | reservations |
| T4 | `RESERVED` | `IN_USE` | `POST /vehicles/{id}/start-use` (con `reservation_id` coincidente) | síncrono | rides |
| T5 | `AVAILABLE` | `IN_USE` | `POST /vehicles/{id}/start-use` (sin reserva) | síncrono | rides |
| T6 | `IN_USE` | `AVAILABLE` | `RideFinished` (cambia la zona a la de destino) | evento | rides |
| T7 | `IN_USE` | `LOW_BATTERY` | `RideFinished` con `maintenance_flag` activo | evento | rides |
| T8 | `AVAILABLE` | `LOW_BATTERY` | `VehicleBatteryLow`, `VehicleMaintenanceRequired` | evento | maintenance-detector |
| T9 | `AVAILABLE`, `LOW_BATTERY`, `READY_FOR_SERVICE` | `WITHDRAWN` | `POST /vehicles/{id}/transition` (`reason=MAINTENANCE`) | síncrono | maintenance |
| T10 | `AVAILABLE` | `WITHDRAWN` | `POST /vehicles/{id}/transition` (`reason=RELOCATION`) | síncrono | relocation |
| T11 | `WITHDRAWN`, `READY_FOR_SERVICE` | `CHARGING` / `REPAIRING` | inicio de tarea | síncrono | maintenance |
| T12 | `CHARGING`, `REPAIRING` | `READY_FOR_SERVICE` | fin de tarea | síncrono | maintenance |
| T13 | `READY_FOR_SERVICE` | `AVAILABLE` | reincorporación (con zona) | síncrono | maintenance |
| T14 | `WITHDRAWN` (`reason=RELOCATION`) | `AVAILABLE` | fin de recolocación (zona destino) | síncrono | relocation |
| T15 | cualquiera salvo `RESERVED`, `IN_USE` | `RETIRED` | `VehicleRetired` | evento | inventory |

Reglas adicionales:

- **Alerta pendiente (`maintenance_flag`).** Si llega `VehicleBatteryLow` o `VehicleMaintenanceRequired`
  mientras el vehículo está `RESERVED` o `IN_USE`, no se interrumpe al usuario: se marca el flag y la
  transición a `LOW_BATTERY` se aplica cuando el vehículo se libera (T7, o T3 hacia `LOW_BATTERY`).
- **`LOW_BATTERY` no es reservable.** Solo mantenimiento puede actuar sobre él.
- Cada transición aplicada emite **`VehicleStatusChanged`** (`from`, `to`, `reason`, `zone_id`), que
  alimenta al historial, al mart de flota y al dashboard.
- Una transición no válida devuelve **409 Conflict** (síncrona) o se descarta y se registra en el log
  con su `correlation_id` (evento).

## Reserva (dueño: `reservations`)

```mermaid
stateDiagram-v2
  [*] --> PENDING: POST /reservations
  PENDING --> CONFIRMED: POST /confirm
  PENDING --> CANCELLED: POST /cancel
  CONFIRMED --> CANCELLED: POST /cancel
  PENDING --> EXPIRED: 10 min sin confirmar
  CONFIRMED --> EXPIRED: 10 min sin iniciar viaje
  CONFIRMED --> CONSUMED: RideStarted
  CANCELLED --> [*]
  EXPIRED --> [*]
  CONSUMED --> [*]
```

- Cada reserva guarda `expires_at`. Crearla o confirmarla lo fija a *ahora + 10 min*.
- `reservation-expiry` solo expira si `expires_at <= ahora` y el estado sigue siendo `PENDING`/`CONFIRMED`
  (escritura condicional). Si el mensaje llega duplicado o tarde, la operación es un no-op: **idempotente**.
- Un usuario solo puede tener **una reserva activa** a la vez.

## Viaje (dueño: `rides`)

```mermaid
stateDiagram-v2
  [*] --> IN_PROGRESS: POST /rides
  IN_PROGRESS --> FINISHED: POST /rides/{id}/finish
  FINISHED --> [*]
```

- Un usuario solo puede tener **un viaje en curso**.
- Al finalizar se calculan `duration_min` (redondeado hacia arriba) y `cost_eur` (ver
  [reglas de negocio](reglas-negocio.md)).

## Orden de mantenimiento (dueño: `maintenance`)

```mermaid
stateDiagram-v2
  [*] --> OPEN: VehicleBatteryLow / VehicleMaintenanceRequired / manual
  OPEN --> ASSIGNED: asignar técnico
  OPEN --> IN_PROGRESS: retirar vehículo
  ASSIGNED --> IN_PROGRESS: retirar vehículo
  IN_PROGRESS --> COMPLETED: reincorporar vehículo
  OPEN --> CANCELLED
  ASSIGNED --> CANCELLED
  COMPLETED --> [*]
  CANCELLED --> [*]
```

- Como máximo **una orden abierta por vehículo**. Si llega otra alerta del mismo vehículo, se
  añade como motivo a la orden existente (idempotencia).
- Una orden contiene una lista de **tareas** (`CHARGE`, `REPAIR`, `INSPECTION`), cada una con
  `started_at` y `completed_at`.

## Orden de recolocación (dueño: `relocation`)

```mermaid
stateDiagram-v2
  [*] --> CREATED: DemandHotspotDetected / manual
  CREATED --> ASSIGNED
  CREATED --> IN_PROGRESS: vehículos retirados de la zona origen
  ASSIGNED --> IN_PROGRESS: vehículos retirados de la zona origen
  IN_PROGRESS --> COMPLETED: vehículos disponibles en zona destino
  CREATED --> CANCELLED
  ASSIGNED --> CANCELLED
  IN_PROGRESS --> CANCELLED: vehículos devueltos a la zona origen
  COMPLETED --> [*]
  CANCELLED --> [*]
```

- Como máximo **una orden abierta por zona destino** (bloqueo `ZONELOCK#<zona>`). Un
  `DemandHotspotDetected` para una zona que ya tiene orden abierta se ignora.
- Iniciar (`start`) una orden `CREATED` la asigna a quien la inicia, igual que en mantenimiento
  (`OPEN → IN_PROGRESS`).
- `start` retira hasta `quantity` vehículos `AVAILABLE` del tipo en la zona origen (T10); si
  alguno deja de estar disponible entre medias se sigue con los demás y se guarda `moved_count`.
  Sin ningún vehículo disponible la orden no avanza (409 `NO_VEHICLES_AVAILABLE`).
- Cancelar una orden `IN_PROGRESS` devuelve sus vehículos a la zona origen (T14 con la zona
  origen como destino).
