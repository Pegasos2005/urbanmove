# ADR-0001: `availability` como único dueño del estado del vehículo y reserva con escritura condicional

- **Estado:** aceptada
- **Fecha:** 2026-11-26

## Contexto / problema

El estado operativo de un vehículo (`AVAILABLE`, `RESERVED`, `IN_USE`, `CHARGING`…) lo modifican
muchos flujos: reservas, viajes, mantenimiento, recolocación y bajas. Hay que garantizar que:

1. Un vehículo **nunca se reserva dos veces**, aunque lleguen peticiones simultáneas a varias
   réplicas de `reservations`.
2. Las transiciones respetan el ciclo de vida definido (p. ej. no se puede retirar un vehículo en uso).
3. Cada servicio mantiene datos propios (no se comparten tablas).

## Alternativas consideradas

1. **Cada servicio guarda su propia visión del estado** y se sincroniza por eventos.
   Simple de acoplar, pero la consistencia es eventual: dos reservas concurrentes pueden ver
   `AVAILABLE` a la vez. No resuelve el problema 1.
2. **Estado dentro de `inventory`.** Mezcla datos administrativos (compra, modelo) con datos de alta
   frecuencia de escritura; el enunciado pide expresamente no mezclar inventario, reservas y mantenimiento.
3. **Bloqueo distribuido** (p. ej. tabla de locks o Redis). Añade un componente más, con TTLs y
   casos de lock huérfano.
4. **Un servicio `availability` dueño del estado**, que aplica cada transición con una
   **escritura condicional atómica** de DynamoDB (`ConditionExpression: status = :expected`).

## Decisión

Alternativa 4.

- `availability` es el único que escribe el estado y la zona actual del vehículo y valida la tabla de
  transiciones ([estados.md](../architecture/estados.md)).
- Las transiciones que el usuario espera en el momento (`hold`, `start-use`, operaciones de
  mantenimiento) son **llamadas síncronas** con resultado 200/409.
- Las consecuencias (liberar tras cancelar, expirar o finalizar) llegan **por eventos** y también se
  aplican con escritura condicional, por lo que reprocesar un evento es idempotente.
- La reserva se hace en tres pasos: (1) `reservations` bloquea al usuario (una reserva activa),
  (2) llama a `hold` y (3) solo si devuelve 200 persiste la reserva y emite `VehicleReserved`.
  Si falla la persistencia tras un `hold` correcto, se **compensa** publicando
  `ReservationCancelled` (`reason=COMPENSATION`), que libera el vehículo de forma asíncrona.
- `hold` y `start-use` son idempotentes respecto a `reservation_id`/`ride_id`, por lo que el
  cliente puede reintentarlos con seguridad tras un timeout.

## Consecuencias

- ✅ Doble reserva imposible por construcción: DynamoDB serializa las escrituras condicionales sobre
  el mismo ítem, independientemente del número de réplicas.
- ✅ Un único sitio donde documentar y probar las transiciones.
- ⚠️ `availability` está en el camino crítico de reservar e iniciar viaje → debe escalar
  horizontalmente (es *stateless*; el estado vive en DynamoDB) y tener health checks. Es uno de los
  **cuellos de botella** identificados.
- ⚠️ Si `availability` cae, no se pueden crear reservas ni viajes (503 explícito), pero los viajes en
  curso pueden finalizar: `RideFinished` queda en la cola SQS hasta que se recupere.
