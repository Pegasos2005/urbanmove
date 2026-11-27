# Fase 10 — Terraform: Lambdas, Data Lake y analítica en AWS

| | |
|---|---|
| **Responsable** | Helen |
| **Fechas** | 5 dic |
| **Rama** | `fase-10-terraform-datos-eventos` |
| **Depende de** | Fases 08 (Terraform base) y 09 (Lambdas analíticas) |
| **Bloquea a** | 11 |

## Objetivo

Completar la infraestructura en AWS con las 5 Lambdas, el Data Lake en S3 consultable con Athena y
las programaciones, reutilizando los módulos de la fase 08.

## Leer antes

- `docs/fases/README.md` — **Restricciones de AWS Academy**
- `docs/fases/FASE-08-terraform-computo.md` y el código de `infra/terraform/`
- `docs/events/catalogo.md` — colas de cada Lambda
- Código de referencia: `scripts/package_lambda.sh`, `lambdas/*/`

## Tareas

### 1. Lambdas (`infra/terraform/lambdas.tf` + módulo `modules/lambda_function/`)
- Las 5 funciones (`reservation-expiry`, `datalake-ingest`, `maintenance-detector`,
  `datamart-builder`, `relocation-planner`), runtime `python3.13`, rol **`LabRole`**, zip de
  `build/lambdas/` (ejecutar `scripts/package_lambda.sh` desde `deploy.sh`).
- Log group por función (retención 7 días).
- *Event source mappings* SQS para las 3 primeras (`batch_size` 10,
  `function_response_types = ["ReportBatchItemFailures"]`, `maximum_concurrency` 5 → procesamiento
  en paralelo acotado).
- Programación `rate(5 minutes)` con EventBridge (regla en el bus `default`) para `datamart-builder` y
  `relocation-planner`; DLQ de invocación asíncrona para ambas.
- Variables de entorno: URLs vía ALB, bucket, tablas, umbrales, `JWT_SECRET` desde SSM.

### 2. Data Lake y analítica
- Bucket S3 `urbanmove-datalake-<sufijo aleatorio>` con bloqueo de acceso público, cifrado SSE-S3,
  `force_destroy = true` y *lifecycle*: `raw/` a Glacier IR a los 30 días (documentarlo aunque el
  proyecto dure menos).
- **Glue Data Catalog**: base de datos `urbanmove` y tablas externas para `trusted` (particionadas por
  `event_type`, `year`, `month`, `day`) y para cada mart de `curated` (JSON). Usar *partition
  projection* para no necesitar crawlers.
- **Athena**: workgroup `urbanmove` con resultados en `s3://…/athena-results/`.
- `docs/analytics/consultas-athena.md`: al menos 6 consultas de ejemplo (una por mart importante) con
  su resultado capturado en AWS.

### 3. Integración con el despliegue
- Incluir el empaquetado y las Lambdas en `scripts/deploy.sh` y verificar que `scripts/destroy.sh`
  lo elimina todo.
- Ampliar `scripts/smoke_aws.sh`: publicar un evento de prueba y comprobar que aparece en `trusted/`.

## Criterios de aceptación

- [ ] `terraform validate`/`fmt` en verde en el CI.
- [ ] En AWS: registrar un usuario → objeto en `raw/` y `trusted/` en segundos.
- [ ] En AWS: el builder se ejecuta cada 5 min (ver CloudWatch Logs) y `SELECT … FROM demand` en
      Athena devuelve filas.
- [ ] Reserva sin confirmar expira a los 10 min en AWS (Lambda `reservation-expiry`).
- [ ] Capturas de Lambda, S3, Athena y CloudWatch en `docs/evidencias/aws/`.
- [ ] `scripts/destroy.sh` lo elimina todo.
