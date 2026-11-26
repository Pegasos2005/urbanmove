# Planificación y reparto de trabajo

## Equipo

| Integrante | GitHub | Área principal |
|---|---|---|
| Cristian Tomás Vega Appelqvist | [@Pegasos2005](https://github.com/Pegasos2005) | Usuarios, reservas, viajes, historial e infraestructura |
| Helen González Báez | [@heleengb](https://github.com/heleengb) | Flota, mantenimiento, recolocación y analítica |

El trabajo se reparte **al 50 %**. Cada integrante es responsable de implementar, probar y documentar sus
componentes; las tareas transversales se hacen en conjunto y ambos revisan los pull requests del otro.

## Reparto de componentes

| Componente | Cristian | Helen |
|---|:---:|:---:|
| **Microservicios** | | |
| zones | ✔ | |
| identity | ✔ | |
| profiles | ✔ | |
| reservations | ✔ | |
| rides | ✔ | |
| history | ✔ | |
| inventory (+ adquisiciones) | | ✔ |
| availability | | ✔ |
| telemetry (+ incidencias) | | ✔ |
| maintenance | | ✔ |
| relocation | | ✔ |
| analytics | | ✔ |
| **Lambdas** | | |
| reservation-expiry | ✔ | |
| datalake-ingest | ✔ | |
| maintenance-detector | | ✔ |
| datamart-builder | | ✔ |
| relocation-planner | | ✔ |
| **Interfaces** | | |
| App de usuarios | ✔ | |
| Dashboard operativo | ✔ | |
| App de mantenimiento | | ✔ |
| **Infraestructura y DevOps** | | |
| Terraform (red, ECS, ECR, ALB) | ✔ | |
| Terraform (eventos, colas, Lambdas, S3, Athena) | | ✔ |
| **Conjunto** | | |
| Arquitectura, contratos de API y eventos, ADRs | ✔ | ✔ |
| CI/CD, observabilidad, pruebas de fallo y de carga | ✔ | ✔ |
| Informe final y defensa | ✔ | ✔ |

## Calendario (20 de noviembre – 15 de diciembre de 2026)

| Fechas | Fase | Contenido | Estado |
|---|---|---|---|
| 20 – 23 nov | 0. Análisis | Lectura del enunciado, decisiones de plataforma (AWS Academy, Python), reparto | ✅ |
| 24 – 26 nov | 1. Base y contratos | Laboratorio de eventos en AWS, monorepo, CI, LocalStack, servicio `zones`, contratos (estados, eventos, APIs, propiedad de datos), ADR-0001 y ADR-0002 | ✅ |
| 27 nov – 1 dic | 2. Núcleo | identity, profiles, inventory, availability, reservations, rides, history; consumidores de eventos con SQS + DLQ en local | ⏳ |
| 2 – 5 dic | 3. Mantenimiento | telemetry, maintenance, relocation; Lambdas `reservation-expiry` y `maintenance-detector` | |
| 6 – 8 dic | 4. Analítica e interfaces | `datalake-ingest`, `datamart-builder`, `relocation-planner`, analytics; app de usuarios, app de mantenimiento y dashboard | |
| 9 – 11 dic | 5. Despliegue en AWS | Terraform, ECR/ECS, CloudWatch (logs, métricas, alarmas), escenarios de fallo, prueba de carga | |
| 12 – 14 dic | 6. Cierre | Informe PDF, diagramas C4, evidencias, limpieza de recursos, ensayo de la defensa | |
| **15 dic** | **Entrega** | | |

## Forma de trabajo

- Cada integrante trabaja en su propia rama y entrega mediante **pull request a `main`**.
- El CI (lint, tests, build de imágenes) debe pasar antes de hacer merge.
- Los contratos de `docs/` son la referencia común: cualquier cambio en un evento o endpoint
  compartido se acuerda y se documenta en el mismo PR.
