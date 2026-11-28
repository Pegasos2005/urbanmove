# Fase 04 — Lambdas de expiración de reservas e ingesta al Data Lake ✅

| | |
|---|---|
| **Responsable** | Tomás |
| **Fechas** | 27 – 29 nov |
| **Rama** | `fase-04-lambdas-expiracion-ingesta` |
| **Depende de** | Fase 02 |
| **Bloquea a** | 09 (los data marts leen el Data Lake) |
| **Estado** | Completada el 27 nov |

## Objetivo

Implementar las dos primeras funciones Lambda obligatorias, conectadas a eventos reales, y el
mecanismo común para empaquetarlas y desplegarlas en LocalStack.

## Leer antes

- `docs/fases/README.md`
- `docs/events/catalogo.md` — colas `reservation-expiry` (delay 600 s) y `datalake-ingest`
- `docs/events/envelope.schema.json`
- `docs/architecture/estados.md` — sección Reserva (expiración idempotente)
- Enunciado, sección 8.1 (zonas raw/trusted/curated y particionado)
- Código de referencia: `services/reservations/reservations/main.py` (`/expire`),
  `libs/common/urbanmove_common/http.py` y `auth.py` (`service_token`)

## Tareas

### 1. Estructura común de Lambdas
- `lambdas/<nombre>/<modulo>/handler.py`, `lambdas/<nombre>/tests/`, `lambdas/<nombre>/pyproject.toml`
  (miembro del workspace: añadir `"lambdas/*"` a `members` en el `pyproject.toml` raíz y
  `lambdas` a `testpaths`).
- `scripts/package_lambda.sh <nombre>`: genera `build/lambdas/<nombre>.zip` con el código, sus
  dependencias y `libs/common` (pip install `--target`). Sin dependencias ya incluidas en el runtime
  (boto3).
- `scripts/deploy_lambdas_local.sh`: crea/actualiza las funciones en LocalStack (`awslocal lambda
  create-function`, runtime `python3.13`, rol ficticio `arn:aws:iam::000000000000:role/lambda-role`)
  y su *event source mapping* con la cola correspondiente y `FunctionResponseTypes=ReportBatchItemFailures`.

### 2. Lambda `reservation-expiry`
- Disparada por la cola `reservation-expiry` (ya creada con `DelaySeconds=600`).
- Por cada mensaje: extraer el envelope (`detail`), tomar `reservation_id` y llamar a
  `POST {RESERVATIONS_URL}/reservations/{id}/expire` con un token `service_token("reservation-expiry")`
  y el `X-Correlation-ID` del evento.
- Respuestas: 200 (expirada o no-op) → éxito; 404 → éxito con aviso; error de red/5xx →
  incluir en `batchItemFailures` para reintento (y DLQ tras 5 intentos).
- Variables: `RESERVATIONS_URL`, `JWT_SECRET`.
- Para la demo local, permitir reducir el retraso: documentar cómo crear la cola con delay menor o
  enviar el mensaje a mano.

### 3. Lambda `datalake-ingest`
- Disparada por la cola `datalake-ingest` (todos los eventos `urbanmove.*`).
- **Raw**: guardar el mensaje tal cual en
  `s3://$DATALAKE_BUCKET/raw/year=YYYY/month=MM/day=DD/source=<servicio>/<event_id>.json`.
- **Trusted**: validar contra `docs/events/envelope.schema.json` (copiar el esquema al paquete;
  dependencia `jsonschema`), normalizar (timestamp en UTC ISO, `source` sin prefijo como campo
  `service`) y guardar en
  `trusted/event_type=<tipo>/year=YYYY/month=MM/day=DD/<event_id>.json`.
- Eventos inválidos: solo raw + `quarantine/…` + log de error con `correlation_id`; no reintentar.
- Idempotente por construcción (la clave S3 es el `event_id`).
- Variables: `DATALAKE_BUCKET` (local: `urbanmove-datalake-local`).

### 4. Integración
- Tests con `moto` (S3, SQS) y `httpx.MockTransport` para la llamada a reservations.
- CI: añadir un job `lambdas` que ejecute `scripts/package_lambda.sh` para cada Lambda y publique los
  zip como artefacto.
- README: sección "Lambdas" con cómo empaquetar y desplegar en LocalStack.

## Criterios de aceptación

- [x] Tests: expiración correcta, no-op, 404, fallo de red → `batchItemFailures`.
- [x] Tests: evento válido → raw + trusted con las rutas exactas; inválido → raw + quarantine.
- [x] En local, tras registrar un usuario, `awslocal s3 ls --recursive s3://urbanmove-datalake-local/trusted/`
      muestra `event_type=UserRegistered/...`.
- [x] En local, una reserva no confirmada pasa a `EXPIRED` al vencer el retraso.
- [ ] …y el vehículo vuelve a `AVAILABLE` (pendiente de la fase 03).
- [x] Zips generados con `scripts/package_lambda.sh --all`.
- [ ] Job `lambdas` del CI en verde (pendiente del primer push de la rama).

## Resultado

- `libs/common` separado en núcleo sin FastAPI (`tokens`, `context`) y extra `service`, para que las
  Lambdas pesen poco (568 KB y 1,1 MB).
- Verificado en LocalStack: un registro real aparece en `raw/` y `trusted/` en ~4 s; una reserva
  `PENDING` caducada pasa a `EXPIRED` al vencer el retraso de la cola y su `ReservationExpired`
  también llega al Data Lake.
- La expiración de extremo a extremo con un vehículo real (vuelta a `AVAILABLE`) queda pendiente de
  la fase 03.
