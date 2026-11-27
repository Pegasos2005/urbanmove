# UrbanMove

Sistema distribuido de movilidad urbana (bicicletas y patinetes eléctricos) basado en
microservicios, funciones Lambda, eventos y una capa analítica (Data Lake + data marts).

Proyecto final de **Computación en la Nube** — Grado en Ingeniería Informática, ULPGC.

## Estructura del repositorio

```
libs/common/          Utilidades compartidas: envelope de eventos, logging JSON, correlation id
services/<servicio>/  Un microservicio por carpeta (FastAPI + Dockerfile + tests)
lambdas/              Funciones Lambda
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

Parar y borrar el entorno: `docker compose down`.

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

- **SELinux (Fedora/RHEL):** los volúmenes del compose usan la opción `:z`.
- **LocalStack:** se usa `4.14.0` porque las versiones `2026.x` requieren
  `LOCALSTACK_AUTH_TOKEN` (ver `.env.example`).
- **Credenciales:** nunca se versionan. AWS Academy se configura en `~/.aws/credentials`.

## Equipo

Cristian Tomás Vega Appelqvist ([@Pegasos2005](https://github.com/Pegasos2005)) y
Helen González Báez ([@heleengb](https://github.com/heleengb)).
Reparto y calendario en [docs/planificacion.md](docs/planificacion.md).
