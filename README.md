# UrbanMove

Sistema distribuido de movilidad urbana (bicicletas y patinetes eléctricos) basado en
microservicios, funciones Lambda, eventos y una capa analítica (Data Lake + data marts).

Proyecto final de **Computación en la Nube** — Grado en Ingeniería Informática, ULPGC.

## Estructura del repositorio

```
libs/common/          Utilidades compartidas: envelope de eventos, logging JSON, correlation id
services/<servicio>/  Un microservicio por carpeta (FastAPI + Dockerfile + tests)
lambdas/<nombre>/     Funciones Lambda (paquete Python + tests)
apps/                 Clientes: app de usuarios, app de mantenimiento, dashboard
infra/terraform/      Infraestructura AWS como código
infra/localstack/     Inicialización del entorno local (tablas, bus, bucket, semillas)
scripts/aws-lab/      Laboratorios manuales con AWS CLI
docs/                 Arquitectura, ADRs, contratos de API y de eventos
```

## Requisitos

- Docker + Docker Compose
- [uv](https://docs.astral.sh/uv/) (gestor de paquetes Python)
- AWS CLI v2 y Terraform (solo para desplegar en AWS)

## Arranque local

```bash
docker compose up --build
```

Levanta LocalStack (S3, DynamoDB, EventBridge, SQS, SNS, Lambda emulados) y los
microservicios. El script `infra/localstack/init/ready.d/01-bootstrap.sh` crea
automáticamente el bucket del Data Lake, el bus `urbanmove-bus`, las tablas DynamoDB
y los datos semilla.

| Servicio | URL | Documentación API |
|---|---|---|
| zones | http://localhost:8001 | http://localhost:8001/docs |
| identity | http://localhost:8002 | http://localhost:8002/docs |
| profiles | http://localhost:8003 | http://localhost:8003/docs |
| reservations | http://localhost:8004 | http://localhost:8004/docs |
| rides | http://localhost:8005 | http://localhost:8005/docs |
| history | http://localhost:8006 | http://localhost:8006/docs |
| inventory | http://localhost:8007 | http://localhost:8007/docs |
| availability | http://localhost:8008 | http://localhost:8008/docs |
| telemetry | http://localhost:8009 | http://localhost:8009/docs |
| maintenance | http://localhost:8010 | http://localhost:8010/docs |
| relocation | http://localhost:8011 | http://localhost:8011/docs |
| app-users | http://localhost:8501 | — |
| LocalStack | http://localhost:4566 | — |

Usuario administrador local: `admin@urbanmove.es` / `admin12345` (configurable con `ADMIN_PASSWORD`).

Prueba rápida del flujo de eventos (registro → `UserRegistered` → perfil e historial):

```bash
curl -X POST localhost:8002/auth/register -H 'Content-Type: application/json' \
  -d '{"email":"ana@urbanmove.es","name":"Ana","password":"secreto123"}'
TOKEN=$(curl -s -X POST localhost:8002/auth/login -H 'Content-Type: application/json' \
  -d '{"email":"ana@urbanmove.es","password":"secreto123"}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
curl localhost:8003/profiles/<user_id> -H "Authorization: Bearer $TOKEN"
```

### Flota de prueba

Con el entorno levantado, `scripts/seed_fleet.py` registra 40 vehículos (20 bicis y 20 patinetes,
`bike-001`…, `scooter-001`…) repartidos en las 4 zonas, usando el admin local. Es idempotente:
si los vehículos ya existen no se duplican. `inventory` publica `VehiclePurchased` y
`availability` los deja `AVAILABLE` en su zona en un par de segundos.

```bash
uv run python scripts/seed_fleet.py                      # opciones: --bikes N --scooters N
curl "localhost:8008/availability?zone_id=triana" -H "Authorization: Bearer $TOKEN"
```

Flujo completo: `GET :8008/availability?zone_id=triana` → `POST :8004/reservations`
(`{"vehicle_id"}`) → `POST :8005/rides` (`{"vehicle_id", "reservation_id"}`) →
`POST :8005/rides/{id}/finish` (`{"destination_zone_id": "vegueta"}`) →
`GET :8008/vehicles/{id}/status` muestra `AVAILABLE` en `vegueta`.

### Telemetría y mantenimiento

`telemetry` mantiene batería, km y usos de cada vehículo a partir de los eventos (un viaje de
10 min gasta un 5 % en bici y un 10 % en patinete). `scripts/simulate_telemetry.py` baja la
batería de N vehículos aleatorios para la demo, y `GET :8009/telemetry/alerts` los muestra:

```bash
uv run python scripts/simulate_telemetry.py -n 3          # o --vehicle bike-001 --battery 8
curl localhost:8009/telemetry/alerts -H "Authorization: Bearer $ADMIN"
```

Flujo de mantenimiento (token MAINTENANCE o ADMIN), todo en `:8010/maintenance-orders`:
`POST /` (`{"vehicle_id": "bike-001", "reasons": ["BATTERY_LOW"]}`) → `POST /{id}/withdraw`
(vehículo `WITHDRAWN`) → `POST /{id}/tasks` (`{"type": "CHARGE"}`, vehículo `CHARGING`) →
`POST /{id}/tasks/{task_id}/complete` (`READY_FOR_SERVICE`) → `POST /{id}/return-to-service`
(`{"zone_id": "triana"}`, vehículo `AVAILABLE`). Después `GET :8009/telemetry/bike-001` muestra
la batería al 100 % y `GET :8006/history/vehicles/bike-001` todo el ciclo.

Con la Lambda `maintenance-detector` desplegada (ver [Lambdas](#lambdas)) las órdenes se crean
solas: `simulate_telemetry.py` baja la batería → `TelemetryReported` → la Lambda publica
`VehicleBatteryLow` → `maintenance` abre la orden (`origin=AUTO`) y `availability` pasa el
vehículo a `LOW_BATTERY`:

```bash
uv run python scripts/simulate_telemetry.py --vehicle bike-001 --battery 8
curl "localhost:8010/maintenance-orders?vehicle_id=bike-001" -H "Authorization: Bearer $ADMIN"
curl localhost:8008/vehicles/bike-001/status -H "Authorization: Bearer $ADMIN"   # LOW_BATTERY
```

### Recolocación

`relocation` (`:8011/relocation-orders`) crea órdenes a mano o al recibir `DemandHotspotDetected`
(lo publicará `relocation-planner` en la fase 09). Una orden abierta por zona destino. Para probarlo
sin el planificador, publicar el evento a mano en el bus local:

```bash
AWS_ACCESS_KEY_ID=test AWS_SECRET_ACCESS_KEY=test AWS_DEFAULT_REGION=us-east-1   aws --endpoint-url http://localhost:4566 events put-events --entries '[{
    "EventBusName": "urbanmove-bus", "Source": "urbanmove.relocation-planner",
    "DetailType": "DemandHotspotDetected",
    "Detail": "{\"event_id\":\"demo-1\",\"event_type\":\"DemandHotspotDetected\",\"schema_version\":\"1.0\",\"timestamp\":\"2026-12-02T10:00:00+00:00\",\"source\":\"urbanmove.relocation-planner\",\"correlation_id\":\"demo-hotspot\",\"data\":{\"target_zone_id\":\"vegueta\",\"source_zone_id\":\"las-canteras\",\"vehicle_type\":\"BIKE\",\"available\":1,\"demand_last_hour\":14,\"suggested_quantity\":2,\"window_start\":\"2026-12-02T09:00:00+00:00\",\"window_end\":\"2026-12-02T10:00:00+00:00\"}}"
  }]'
curl localhost:8011/relocation-orders -H "Authorization: Bearer $ADMIN"     # orden AUTO CREATED
```

Después: `POST /{id}/assign` (opcional) → `POST /{id}/start` (retira hasta `quantity` bicis
`AVAILABLE` de `las-canteras`, `WITHDRAWN`) → `POST /{id}/complete` (quedan `AVAILABLE` en
`vegueta`; `delay_min` desde la creación). `POST /{id}/cancel` de una orden en curso devuelve los
vehículos a la zona origen. Orden manual: `POST /relocation-orders` con
`{"source_zone_id", "target_zone_id", "vehicle_type", "quantity"}`.

Parar y borrar el entorno: `docker compose down`.

## App de usuarios

App web en Streamlit (estilo terminal) en **http://localhost:8501**, incluida en `docker compose up`.
Cubre el flujo completo del usuario: registro/login, vehículos disponibles por zona con mapa,
reserva con cuenta atrás, confirmar/cancelar, iniciar y finalizar viaje (duración y coste) e
historial de reservas, viajes y eventos. Cada acción muestra su `correlation_id`.

```bash
uv run python scripts/seed_fleet.py           # necesita vehículos para reservar
URBANMOVE_E2E=1 uv run pytest apps/users      # flujo completo pulsando la app contra los servicios
uv run streamlit run apps/users/users_app/app.py   # ejecutarla fuera de Docker (URLs localhost)
```

Capturas en `docs/evidencias/app-usuarios/`.

## Lambdas

| Lambda | Cola de entrada | Qué hace |
|---|---|---|
| `reservation-expiry` | `reservation-expiry` (retraso = TTL de reserva) | Llama a `POST /reservations/{id}/expire` |
| `datalake-ingest` | `datalake-ingest` (todos los eventos) | Escribe en S3 `raw/`, `trusted/` o `quarantine/` |
| `maintenance-detector` | `maintenance-detector` (`TelemetryReported`, `IncidentReported`) | Publica `VehicleBatteryLow` / `VehicleMaintenanceRequired` (umbrales `BATTERY_LOW_THRESHOLD`, `USES_BEFORE_REVISION`) |

```bash
./scripts/package_lambda.sh --all     # genera build/lambdas/<nombre>.zip (python3.13, x86_64)
./scripts/deploy_lambdas_local.sh     # crea/actualiza las Lambdas en LocalStack y sus colas
```

Para la demo de expiración, usar un TTL corto en ambos lados:

```bash
RESERVATION_TTL_SECONDS=60 docker compose up -d
RESERVATION_TTL_SECONDS=60 ./scripts/deploy_lambdas_local.sh
```

Consultar el Data Lake local:

```bash
AWS_ACCESS_KEY_ID=test AWS_SECRET_ACCESS_KEY=test AWS_DEFAULT_REGION=us-east-1 \
  aws --endpoint-url http://localhost:4566 s3 ls --recursive s3://urbanmove-datalake-local/trusted/
```

## Desarrollo

```bash
uv sync --all-packages     # instala dependencias de todo el monorepo
uv run pytest              # tests de todos los servicios
uv run ruff check .        # análisis estático
uv run ruff format .       # formato
```

Para ejecutar un servicio fuera de Docker contra LocalStack:

```bash
AWS_ENDPOINT_URL=http://localhost:4566 AWS_ACCESS_KEY_ID=test AWS_SECRET_ACCESS_KEY=test \
AWS_DEFAULT_REGION=us-east-1 uv run --package zones uvicorn zones.main:app --reload --port 8001
```

## Convenciones

- **Una tabla por servicio.** Ningún servicio accede a la base de datos de otro.
- **Eventos** con envelope común (`libs/common/urbanmove_common/events.py`):
  `event_id`, `event_type`, `schema_version`, `timestamp`, `source`, `correlation_id`, `data`.
- **Correlation id** en la cabecera `X-Correlation-ID`; se propaga a logs y eventos.
- **Health checks**: `/health` (liveness, incluye estado del consumidor de eventos) y `/ready` (readiness).
- **Consumidores de eventos**: los servicios que consumen eventos lo hacen desde su propia cola SQS
  en un hilo del mismo contenedor (`ENABLE_CONSUMER`), con reintentos y DLQ.
- **Autenticación**: JWT emitido por `identity`; llamadas internas con token de rol `SERVICE`.
- **Logs** en JSON por stdout, consultables con CloudWatch Logs Insights.

## CI

`.github/workflows/ci.yml` ejecuta en cada push/PR: ruff (lint + formato), pytest y
build + smoke test de la imagen Docker de cada servicio.

## Notas

- **SELinux (Fedora/RHEL):** los volúmenes del compose usan la opción `:z` y LocalStack usa
  `security_opt: label=disable` para poder lanzar Lambdas a través de `docker.sock`.
- **Puerto de LocalStack ocupado** (otro proyecto): `LOCALSTACK_PORT=4567 docker compose up -d` y
  `LOCALSTACK_URL=http://localhost:4567 ./scripts/deploy_lambdas_local.sh`.
- **LocalStack:** se usa `4.14.0` porque las versiones `2026.x` requieren
  `LOCALSTACK_AUTH_TOKEN` (ver `.env.example`).
- **Credenciales:** nunca se versionan. AWS Academy se configura en `~/.aws/credentials`.

## Equipo

Cristian Tomás Vega Appelqvist ([@Pegasos2005](https://github.com/Pegasos2005)) y
Helen González Báez ([@heleengb](https://github.com/heleengb)).
Reparto y calendario en [docs/planificacion.md](docs/planificacion.md); encargo detallado de cada
fase en [docs/fases/](docs/fases/README.md).
