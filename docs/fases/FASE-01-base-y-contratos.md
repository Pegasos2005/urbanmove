# Fase 01 — Base del proyecto y contratos ✅

| | |
|---|---|
| **Responsable** | Tomás |
| **Fechas** | 20 – 26 nov |
| **Estado** | Completada |

## Objetivo

Preparar la cuenta de AWS, el repositorio y los contratos comunes para que ambos integrantes puedan
desarrollar en paralelo.

## Qué se hizo

- **AWS Academy**: CLI configurada en `us-east-1`; laboratorio de eventos con EventBridge → SQS → DLQ
  (`scripts/aws-lab/01-eventos-basicos.sh` y su limpieza).
- **Monorepo** con uv workspace, `libs/common` (envelope de eventos, logging JSON, correlation id),
  primer microservicio `zones`.
- **Entorno local**: `docker-compose.yml` + LocalStack 4.14.0 con bootstrap automático.
- **CI** en GitHub Actions: ruff, pytest, build y smoke test de imágenes.
- **Contratos**: servicios y propiedad de datos, estados y transiciones, reglas de negocio,
  catálogo de eventos (26 eventos), endpoints, ADR-0001 y ADR-0002.

## Entregables

`pyproject.toml`, `libs/common/`, `services/zones/`, `infra/localstack/`, `.github/workflows/ci.yml`,
`docs/architecture/`, `docs/events/`, `docs/api/`, `docs/adr/`, `scripts/aws-lab/`.
