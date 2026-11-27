# Fase 09 — Data marts, planificador de recolocación y servicio de analítica

| | |
|---|---|
| **Responsable** | Helen |
| **Fechas** | 3 – 4 dic |
| **Rama** | `fase-09-analitica` |
| **Depende de** | Fase 04 (Data Lake trusted) y 07 (relocation) |
| **Bloquea a** | 10, 11, 12 |

## Objetivo

Construir la **capa analítica**: data marts a partir del Data Lake, la decisión operacional
automática (órdenes de recolocación por demanda) y el servicio que expone los indicadores al
dashboard (enunciado secciones 8.2, 8.3 y 11.3).

## Leer antes

- `docs/fases/README.md`
- Enunciado, sección 8 completa (data marts y uso analítico mínimo)
- `docs/architecture/reglas-negocio.md` — reglas de déficit/exceso y cantidad a mover
- `docs/events/catalogo.md` — campos de cada evento (fuente de los marts) y `DemandHotspotDetected`
- `docs/api/endpoints.md` — sección `analytics`
- Código de referencia: `lambdas/datalake-ingest/` (rutas de `trusted/`)

## Tareas

### 1. Lambda `datamart-builder` (programada cada 5 min)
- Lee de `trusted/` los eventos de la ventana reciente (por defecto últimas 24 h, recorriendo solo las
  particiones `year/month/day` necesarias) y recalcula **por ventanas temporales** (requisito de
  escalabilidad: no reprocesar todo el histórico).
- Construye los **7 data marts**, por zona, franja horaria (hora) y tipo de vehículo:
  | Mart | Fuente | Indicadores |
  |---|---|---|
  | users | UserRegistered, VehicleReserved, RideStarted | usuarios activos por período, top usuarios, cancelaciones por usuario |
  | reservations | VehicleReserved, ReservationCancelled/Expired, RideStarted | reservas por hora/zona/tipo, tasa de expiración, zonas con reservas no usadas |
  | rides | RideFinished | viajes por hora, pares origen→destino frecuentes, duración media, ingresos |
  | fleet | VehicleStatusChanged | último estado de cada vehículo → conteo por estado y zona |
  | maintenance | MaintenanceOrderCreated, VehicleWithdrawn…, VehicleReturnedToService | órdenes por estado, tiempo medio fuera de servicio |
  | operations | RelocationOrderCreated/StatusChanged/Completed | órdenes por estado, retraso medio |
  | demand | VehicleReserved, ReservationRejected, RideStarted + fleet | demanda última hora vs disponibles por zona/tipo → déficit/exceso |
- Escribe cada mart en:
  - `s3://…/curated/domain=<mart>/date=YYYY-MM-DD/hour=HH/part.json` (JSON Lines, para Athena), y
  - tabla DynamoDB `urbanmove-datamarts` (clave `mart` + `bucket`, p. ej. `demand` +
    `2026-12-03T10#triana#BIKE`) para lecturas rápidas del servicio `analytics`.
- Debe poder **fallar a propósito** con `FAIL_MODE=true` (escenario de fallo de la fase 11).

### 2. Lambda `relocation-planner` (programada cada 5 min, tras el builder)
- Lee el mart `demand` y aplica la regla de `reglas-negocio.md`: zona destino con < 3 disponibles y
  > 10 de demanda en la última hora; zona origen con exceso del mismo tipo.
- Publica **`DemandHotspotDetected`** (el servicio `relocation` crea la orden).
- Evitar inundar: no publicar para una zona si ya se publicó en los últimos 15 min (guardar marca
  en `urbanmove-datamarts`, `mart = planner`).

### 3. Servicio `analytics` (puerto 8012)
- Solo lee `urbanmove-datamarts` (no accede a tablas de otros servicios).
- Rutas de `endpoints.md` (`/analytics/fleet`, `/demand`, `/reservations`, `/rides`, `/maintenance`,
  `/operations`, `/users`) con filtros `zone_id`, `vehicle_type`, `from`, `to`.
- `GET /analytics/system-health`: `/health` de cada servicio (URLs por entorno, en paralelo, timeout
  2 s), número de mensajes en cada DLQ (`sqs:GetQueueAttributes`) y los últimos errores (opcional).
- Añadir tabla `urbanmove-datamarts` al bootstrap, servicio al compose (con `ANALYTICS_*_URL`).

### 4. Simulador para la demo
- `scripts/simulate_demand.py`: genera muchas reservas y viajes en una zona y pocas en otra (usuarios
  de prueba) para provocar déficit/exceso. Documentar en el README el flujo 11.3 paso a paso
  (incluido cómo invocar las Lambdas a mano en LocalStack sin esperar 5 min).

## Criterios de aceptación

- [ ] Tests de cada mart con eventos sintéticos (moto S3 + DynamoDB), incluidos los cálculos de la regla.
- [ ] Tests del planner: zona en déficit → evento; sin déficit → nada; antirrebote de 15 min.
- [ ] En local, flujo 11.3: `simulate_demand.py` → ingest → builder → planner → orden en
      `GET :8011/relocation-orders` → completarla.
- [ ] `GET :8012/analytics/demand` y `/fleet` devuelven datos coherentes con lo simulado.
- [ ] `uv run pytest` completo en verde, lint limpio, CI en verde.
