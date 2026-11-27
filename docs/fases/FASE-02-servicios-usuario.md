# Fase 02 — Servicios del dominio de usuario ✅

| | |
|---|---|
| **Responsable** | Tomás |
| **Fechas** | 26 – 27 nov |
| **Estado** | Completada |

## Objetivo

Implementar los microservicios que usa el usuario final y la infraestructura común para
autenticación, llamadas entre servicios y consumo de eventos.

## Qué se hizo

| Servicio | Puerto local | Resumen |
|---|---|---|
| identity | 8002 | Registro, login, JWT con roles, alta de personal, admin inicial |
| profiles | 8003 | Perfil creado al consumir `UserRegistered`; baja lógica |
| reservations | 8004 | Crear/confirmar/cancelar/expirar; 1 reserva activa por usuario; compensación |
| rides | 8005 | Inicio/fin de viaje, coste, degradación si `zones` no responde |
| history | 8006 | Línea temporal por usuario, vehículo y `correlation_id` |

Ampliación de `libs/common`:

| Módulo | Uso |
|---|---|
| `auth` | JWT, `require_roles`, `ensure_self_or_admin`, `service_token` |
| `http` | `ServiceClient`: timeouts, reintentos, `DependencyUnavailable` → 503 |
| `clients` | `AvailabilityClient` (contrato `hold`/`start-use`) y `ZonesClient` |
| `consumer` | `EventConsumer` (SQS, reintentos, DLQ) y `ProcessedEvents` (idempotencia) |
| `locks` | `UserLock`: una operación activa por usuario |
| `service` | `create_app`: `/health`, `/ready`, middleware y consumidor |
| `dynamo`, `testing` | Utilidades de DynamoDB y de tests |

Además: `services/Dockerfile` común, bootstrap con 6 tablas y 10 colas con DLQ y regla, 65 tests.

## Pendiente para otras fases

- `reservations` y `rides` responden **503** hasta que exista `availability` (fase 03).
- La expiración real de reservas llega con la Lambda `reservation-expiry` (fase 04).
