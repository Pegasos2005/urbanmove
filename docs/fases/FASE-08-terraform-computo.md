# Fase 08 — Terraform: red, contenedores, tablas y colas en AWS

| | |
|---|---|
| **Responsable** | Tomás |
| **Fechas** | 2 – 4 dic |
| **Rama** | `fase-08-terraform-computo` |
| **Depende de** | Fases 01–03 (los servicios que existan se despliegan; el resto se añade después) |
| **Bloquea a** | 10, 11 |

## Objetivo

Desplegar los microservicios en **AWS Academy** con infraestructura como código: imágenes en ECR,
contenedores en ECS Fargate detrás de un ALB, tablas DynamoDB y colas SQS/EventBridge. Debe poder
crearse y destruirse con un comando por el coste.

## Leer antes

- `docs/fases/README.md` — sección **Restricciones de AWS Academy**
- `docs/architecture/servicios.md` — servicios y tablas
- `docs/events/catalogo.md` — reglas de enrutamiento (colas y patrones)
- `infra/localstack/init/ready.d/01-bootstrap.sh` — lo que hay que replicar en AWS
- `scripts/aws-lab/01-eventos-basicos.sh` — política de cola SQS para EventBridge
- `docs/api/endpoints.md` — prefijos de ruta por servicio (enrutado del ALB)

## Tareas

### 1. Estructura `infra/terraform/`
```
infra/terraform/
  main.tf  variables.tf  outputs.tf  versions.tf  terraform.tfvars.example
  modules/
    dynamodb_table/     # tabla on-demand con GSIs opcionales
    consumer_queue/     # regla EventBridge + cola + DLQ + política (maxReceiveCount=5)
    ecs_service/        # task definition, servicio, target group, regla de listener, logs
```
- Estado local (no versionar `*.tfstate`). Proveedor AWS en `us-east-1`.
- **Roles**: `data "aws_iam_role" "lab" { name = "LabRole" }` para ejecución y tarea de ECS. No crear
  roles IAM.
- **Red**: VPC por defecto y sus subredes públicas; tareas Fargate con IP pública; **sin NAT**.
  Security groups: ALB abierto en 80; tareas solo desde el ALB.

### 2. Recursos
- **ECR**: un repositorio por servicio (`urbanmove/<servicio>`), `force_delete = true`.
- **DynamoDB**: todas las tablas del bootstrap (módulo `dynamodb_table`), on-demand.
- **EventBridge + SQS**: bus `urbanmove-bus` y las 10 colas del catálogo con el módulo
  `consumer_queue` (incluida `reservation-expiry` con delay 600 s).
- **Secreto JWT**: `random_password` → **SSM Parameter Store** `SecureString`
  `/urbanmove/jwt-secret`; las tareas lo reciben con `secrets` de la task definition.
- **ECS**: cluster Fargate; un servicio por microservicio (0,25 vCPU / 0,5 GB), `desired_count = 1`,
  logs en CloudWatch (`/ecs/urbanmove/<servicio>`, retención 7 días), health check `/health`,
  **circuit breaker con rollback** activado.
- **ALB** único con reglas por prefijo de ruta (ver lista en `endpoints.md`), una por servicio.
  Las URLs internas entre servicios (`AVAILABILITY_URL`, `ZONES_URL`, …) apuntan al DNS del ALB.
- **Escalado**: `aws_appautoscaling_target`/`policy` con *target tracking* de CPU (60 %) para
  `reservations`, `rides` y `availability` (min 1, max 3).
- Variables de entorno de cada servicio iguales a las de `docker-compose.yml` (sin `AWS_ENDPOINT_URL`
  ni credenciales).

### 3. Scripts
- `scripts/deploy.sh`: login en ECR → build y push de cada imagen (tag = commit corto) →
  `terraform apply -var image_tag=...` → imprime la URL del ALB.
- `scripts/destroy.sh`: `terraform destroy` + comprobación de que no queda nada caro.
- `scripts/smoke_aws.sh`: llama a `/health` de cada servicio a través del ALB.
- README: sección "Despliegue en AWS" con requisitos, comandos y **coste estimado** por hora.

### 4. ADR
- `docs/adr/0003-despliegue-ecs-fargate.md`: ECS Fargate vs EC2+compose vs App Runner;
  por qué no hay NAT; por qué el despliegue es un script local y no desde el CI (credenciales
  temporales de Academy).

## Criterios de aceptación

- [ ] `terraform validate` y `terraform fmt -check` pasan (añadirlos al CI con `hashicorp/setup-terraform`).
- [ ] `scripts/deploy.sh` despliega desde cero en la cuenta de Academy; `scripts/smoke_aws.sh` → todos `ok`.
- [ ] Flujo de registro + login funciona contra el ALB; el perfil se crea (eventos reales en AWS).
- [ ] Logs JSON visibles en CloudWatch Logs con `correlation_id`.
- [ ] `scripts/destroy.sh` deja la cuenta sin ALB, servicios ECS ni NAT (comprobado con la CLI).
- [ ] Capturas de consola (ECS, ALB, CloudWatch) en `docs/evidencias/aws/`.
