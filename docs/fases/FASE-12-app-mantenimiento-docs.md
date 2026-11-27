# Fase 12 — App de mantenimiento y documentación arquitectónica final

| | |
|---|---|
| **Responsable** | Helen |
| **Fechas** | 6 – 7 dic |
| **Rama** | `fase-12-app-mantenimiento-docs` |
| **Depende de** | Fases 05, 07 y 09 |

## Objetivo

Construir la interfaz del personal de mantenimiento y operaciones y completar la **documentación
arquitectónica obligatoria** (enunciado 4.2 y 13).

## Leer antes

- `docs/fases/README.md`
- Enunciado: 3.2, 4.2, 11.2, 11.3 y 13
- `docs/fases/FASE-06-app-usuarios.md` y `apps/users/` (misma estructura y estilo)
- Toda la carpeta `docs/`

## Tareas

### 1. App de mantenimiento (`apps/maintenance/`, Streamlit, puerto 8502)
Mismo estilo que la app de usuarios (funcional, cercano a una CLI). Login con rol MAINTENANCE.

| Pantalla | Funcionalidad (enunciado 3.2) |
|---|---|
| Alertas | Vehículos con batería baja, avería o uso anómalo (`/telemetry/alerts`, `/vehicles?status=LOW_BATTERY`) |
| Órdenes de mantenimiento | Listar, asignar, retirar vehículo, iniciar/completar tareas (recarga, reparación, revisión), reincorporar eligiendo zona |
| Incidencias | Listar y registrar incidencias |
| Recolocación | Órdenes generadas por el sistema; marcar asignada → en curso → completada |
| Flota | Registrar compra de vehículos (`/inventory/vehicles`), resumen por zona y estado (`/availability/summary`), historial de un vehículo |

Capturas en `docs/evidencias/app-mantenimiento/`.

### 2. Documentación arquitectónica (`docs/architecture/`)
Diagramas en **Mermaid** (se renderizan en GitHub) o PlantUML/C4, siempre relacionados con el código real:

- [ ] `c4-contexto.md`: actores (usuario, técnico, operador/admin), las 3 apps, sistema UrbanMove,
      sistemas externos simulados (pagos, telemetría IoT), límites del sistema.
- [ ] `c4-contenedores.md`: microservicios, Lambdas, tablas, bus, colas, Data Lake, data marts, ALB
      (vista de despliegue en AWS y en local).
- [ ] `c4-componentes.md`: componentes internos de **reservations** y **rides** (router, repositorio,
      bloqueo de usuario, cliente de availability, publicador, consumidor).
- [ ] `secuencias.md`: diagramas de secuencia de **reserva**, **inicio de viaje**, **retirada por
      mantenimiento** y **recolocación** (incluir llamadas síncronas, eventos y colas).
- [ ] Revisar `servicios.md` (tabla de propiedad de datos) y `estados.md` frente al código final.

### 3. Contratos
- [ ] `scripts/export_openapi.py`: genera `docs/api/openapi/<servicio>.json` importando cada app
      FastAPI; añadirlo al CI y versionar el resultado.
- [ ] `docs/events/asyncapi.yaml` (AsyncAPI 3.0): canales (colas), mensajes con el envelope y el
      esquema de `data` de cada evento del catálogo.
- [ ] `docs/analytics/data-marts.md`: descripción de los 7 marts (finalidad, granularidad, fuente,
      ejemplo de consulta y captura).

## Criterios de aceptación

- [ ] Flujos 11.2 y 11.3 completos desde la app de mantenimiento.
- [ ] Todos los diagramas de 4.2 presentes y coherentes con el código (nombres de servicios, tablas y eventos reales).
- [ ] OpenAPI exportado de todos los servicios y AsyncAPI válido.
- [ ] Lint, tests y CI en verde.
