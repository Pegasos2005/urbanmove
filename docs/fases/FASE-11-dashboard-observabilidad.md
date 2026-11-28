# Fase 11 — Dashboard operativo, observabilidad, fallos y carga

| | |
|---|---|
| **Responsable** | Tomás |
| **Fechas** | 5 – 7 dic |
| **Rama** | `fase-11-dashboard-observabilidad` |
| **Depende de** | Fases 09 (analytics) y 10 (todo desplegado en AWS) |

## Objetivo

Construir el **dashboard operativo** (tercera interfaz obligatoria), la **observabilidad** en
CloudWatch y las **evidencias** de tolerancia a fallos y escalabilidad que exige el enunciado
(secciones 3.3, 7, 10 y flujos 11.4 y 11.5).

## Leer antes

- `docs/fases/README.md`
- Enunciado: 3.3 (indicadores mínimos), 7 (tolerancia y escalabilidad), 10 (observabilidad), 11.4 y 11.5
- `docs/api/endpoints.md` — sección `analytics`
- `docs/adr/0002-eventbridge-sqs-por-consumidor.md` (escenarios de fallo)

## Tareas

### 1. Dashboard (`apps/dashboard/`, Streamlit, puerto 8503)
- Login como ADMIN; datos solo de `analytics` (`/analytics/*`). Botón "Actualizar" y
  autorrefresco opcional cada 30 s; filtros de zona, tipo y ventana temporal.
- Secciones mínimas (enunciado 3.3):
  | Sección | Fuente |
  |---|---|
  | Flota: disponibles, reservados, en uso, en carga, en reparación, retirados (tarjetas + barras por zona) | `/analytics/fleet` |
  | Reservas y viajes por hora, zona y tipo (gráficos de líneas/barras) | `/analytics/reservations`, `/rides` |
  | Zonas con déficit/exceso (tabla coloreada) | `/analytics/demand` |
  | Órdenes de mantenimiento y recolocación abiertas/en curso/completadas | `/analytics/maintenance`, `/operations` |
  | Salud: servicios activos, mensajes en DLQ, errores recientes | `/analytics/system-health` |
- Cada indicador indica en un `st.caption` qué servicios/eventos lo alimentan (enunciado 11.4, paso 4).

### 2. Observabilidad en AWS (`infra/terraform/observability.tf`)
- **Métricas** con *metric filters* sobre los logs JSON (o EMF): reservas creadas, viajes
  finalizados, eventos procesados/fallidos por consumidor, errores 5xx.
- **Alarmas**: mensajes visibles en cualquier DLQ > 0; servicio ECS con tareas en ejecución < 1;
  errores de Lambda > 0.
- **CloudWatch Dashboard** `urbanmove` con esas métricas + CPU de ECS + invocaciones/errores de Lambda.
- `docs/observabilidad.md`: consultas de **CloudWatch Logs Insights** para seguir un
  `correlation_id` por todos los servicios, con captura.

### 3. Escenarios de fallo (mínimo dos, enunciado 7.1 y 11.5)
Scripts en `scripts/fallos/` y documentación con capturas en `docs/evidencias/fallos.md`:
1. **Caída de `history`**: parar el servicio (`docker compose stop history` / `desired_count=0`) →
   hacer reservas y viajes → los eventos se acumulan en `history-events` → arrancarlo → se procesan
   todos; ningún evento perdido; el resto de flujos no se ve afectado.
2. **Fallo temporal de la Lambda de data marts** (`FAIL_MODE=true`): reintentos → mensajes en DLQ y
   alarma → quitar el fallo → **redrive** de la DLQ → el mart se actualiza.
3. (Opcional) `zones` caído → finalizar viaje con `zone_validated=false` (degradación).

### 4. Prueba de carga
- `tests/load/locustfile.py` (Locust): usuarios que consultan disponibles, reservan, inician y
  finalizan viajes. Ejecutar contra AWS con 50 usuarios durante 5 min; capturar el escalado de
  `reservations`/`rides` (1 → N tareas) y latencias.
- Documentar en `docs/evidencias/carga.md` los **dos cuellos de botella** identificados
  (`availability` en el camino crítico y consumidores de eventos) y su mitigación.

## Criterios de aceptación

- [ ] Dashboard muestra todos los indicadores de 3.3 con datos reales; antes/después de una
      recolocación se aprecia el cambio (flujo 11.4).
- [ ] Alarmas y dashboard de CloudWatch creados por Terraform.
- [ ] Dos escenarios de fallo documentados con evidencias y explicación de qué pieza evita la propagación.
- [ ] Informe de carga con capturas del autoescalado.
