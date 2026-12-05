# Planificación y reparto de trabajo

## Equipo

| Integrante | GitHub | Área principal |
|---|---|---|
| Tomás (Cristian Tomás Vega Appelqvist) | [@Pegasos2005](https://github.com/Pegasos2005) | Usuarios, reservas, viajes, historial, ingesta, app de usuarios, dashboard, cómputo en AWS y observabilidad |
| Helen González Báez | [@heleengb](https://github.com/heleengb) | Flota, disponibilidad, telemetría, mantenimiento, recolocación, analítica, app de mantenimiento, datos/eventos en AWS y documentación arquitectónica |

El trabajo se divide en **12 fases, 6 por integrante**. Cada fase tiene un documento propio en
[`docs/fases/`](fases/README.md) con objetivo, tareas, entregables y criterios de aceptación, pensado
para desarrollarse de forma autónoma. Ambos revisan los pull requests del otro.

## Calendario

Desarrollo del **20 de noviembre al 7 de diciembre**; del 8 al 14 de diciembre, informe y ensayo;
**entrega el 15 de diciembre**.

| Fase | Responsable | Fechas | Contenido | Depende de | Estado |
|---|---|---|---|---|---|
| [01](fases/FASE-01-base-y-contratos.md) | Tomás | 20 – 26 nov | Laboratorio AWS, monorepo, CI, LocalStack, `zones`, contratos y ADRs | — | ✅ |
| [02](fases/FASE-02-servicios-usuario.md) | Tomás | 26 – 27 nov | `identity`, `profiles`, `reservations`, `rides`, `history` | 01 | ✅ |
| [03](fases/FASE-03-inventario-disponibilidad.md) | Helen | 27 – 29 nov | `inventory`, `availability`, semilla de flota | 01 | ✅ |
| [04](fases/FASE-04-lambdas-expiracion-ingesta.md) | Tomás | 27 – 29 nov | Lambdas `reservation-expiry` y `datalake-ingest` (Data Lake raw/trusted) | 02 | ✅ |
| [05](fases/FASE-05-telemetria-mantenimiento.md) | Helen | 30 nov – 1 dic | `telemetry` (+ incidencias), `maintenance` | 03 | ✅ |
| [06](fases/FASE-06-app-usuarios.md) | Tomás | 30 nov – 1 dic | App web de usuarios (Streamlit) | 02, 03 | ✅ |
| [07](fases/FASE-07-deteccion-recolocacion.md) | Helen | 2 dic | Lambda `maintenance-detector`, servicio `relocation` | 05 | ✅ |
| [08](fases/FASE-08-terraform-computo.md) | Tomás | 2 – 4 dic | Terraform: red, ECR, ECS Fargate, ALB, tablas y colas, despliegue | 01–03 | |
| [09](fases/FASE-09-analitica.md) | Helen | 3 – 4 dic | Lambdas `datamart-builder` y `relocation-planner`, servicio `analytics` | 04, 07 | |
| [10](fases/FASE-10-terraform-datos-eventos.md) | Helen | 5 dic | Terraform: Lambdas, S3 Data Lake, Glue/Athena, programaciones | 08, 09 | |
| [11](fases/FASE-11-dashboard-observabilidad.md) | Tomás | 5 – 7 dic | Dashboard, CloudWatch, escenarios de fallo, prueba de carga | 09, 10 | |
| [12](fases/FASE-12-app-mantenimiento-docs.md) | Helen | 6 – 7 dic | App web de mantenimiento, documentación arquitectónica final (C4, secuencias, AsyncAPI) | 07, 09 | |
| — | Ambos | 8 – 14 dic | Informe PDF, evidencias, limpieza de recursos AWS, ensayo de la defensa | todas | |
| — | — | **15 dic** | **Entrega** | | |

```mermaid
gantt
  dateFormat YYYY-MM-DD
  axisFormat %d/%m
  section Tomás
  01 Base y contratos           :done, t1, 2026-11-20, 2026-11-26
  02 Servicios de usuario       :done, t2, 2026-11-26, 2026-11-27
  04 Lambdas expiración/ingesta :done, t4, 2026-11-27, 2026-11-29
  06 App usuarios               :done, t6, 2026-11-30, 2026-12-01
  08 Terraform cómputo          :t8, 2026-12-02, 2026-12-04
  11 Dashboard y observabilidad :t11, 2026-12-05, 2026-12-07
  section Helen
  03 Inventario y disponibilidad :done, h3, 2026-11-27, 2026-11-29
  05 Telemetría y mantenimiento  :done, h5, 2026-11-30, 2026-12-01
  07 Detección y recolocación    :done, h7, 2026-12-02, 2026-12-02
  09 Analítica                   :h9, 2026-12-03, 2026-12-04
  10 Terraform datos/eventos     :h10, 2026-12-05, 2026-12-05
  12 App mantenimiento y docs    :h12, 2026-12-06, 2026-12-07
  section Ambos
  Informe y ensayo               :a1, 2026-12-08, 2026-12-14
```

## Reparto de componentes

| Componente | Tomás | Helen | Fase |
|---|:---:|:---:|:---:|
| zones, identity, profiles, reservations, rides, history | ✔ | | 01–02 |
| inventory, availability | | ✔ | 03 |
| telemetry (+ incidencias), maintenance | | ✔ | 05 |
| relocation | | ✔ | 07 |
| analytics | | ✔ | 09 |
| Lambda reservation-expiry, datalake-ingest | ✔ | | 04 |
| Lambda maintenance-detector | | ✔ | 07 |
| Lambda datamart-builder, relocation-planner | | ✔ | 09 |
| App de usuarios | ✔ | | 06 |
| Dashboard operativo | ✔ | | 11 |
| App de mantenimiento | | ✔ | 12 |
| Terraform: red, ECR, ECS, ALB, DynamoDB, SQS | ✔ | | 08 |
| Terraform: Lambdas, S3, Glue/Athena, programaciones | | ✔ | 10 |
| CloudWatch, escenarios de fallo, prueba de carga | ✔ | | 11 |
| Documentación C4, secuencias, AsyncAPI, data marts | | ✔ | 12 |
| Arquitectura, contratos, CI/CD, informe y defensa | ✔ | ✔ | todas |

## Ruta crítica

`availability` (fase 03) es la pieza de la que dependen reservas, viajes, mantenimiento y
recolocación. Mientras no exista, `reservations` y `rides` responden 503. **Es la prioridad del
27 al 29 de noviembre.**

## Forma de trabajo

- Cada fase en su rama `fase-XX-<nombre>` y **pull request a `main`**; el CI (lint, tests y build de
  imágenes) debe estar en verde antes del merge.
- Al cerrar una fase, marcarla como ✅ en la tabla del calendario.
- Los contratos de `docs/` son la referencia común: cualquier cambio en un evento o endpoint
  compartido se acuerda y se documenta en el mismo PR.
