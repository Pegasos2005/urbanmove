# Fases de desarrollo — instrucciones comunes

Cada archivo `FASE-XX-*.md` es un **encargo autocontenido**. Para trabajar una fase con Claude:

```
Lee docs/fases/README.md y docs/fases/FASE-XX-<nombre>.md y desarrolla la fase completa.
Trabaja en la rama fase-XX-<nombre>. Al terminar, comprueba los criterios de aceptación
y resume qué has hecho y qué queda pendiente.
```

## Instrucciones para Claude (aplican a todas las fases)

### Antes de empezar
1. Lee el documento de la fase y **todos los documentos que cita** en "Leer antes".
2. Revisa el código existente que se indique como referencia y **sigue sus patrones**; no reinventes
   utilidades que ya están en `libs/common`.
3. Si un contrato de `docs/` no encaja con lo que hay que implementar, **no lo cambies en silencio**:
   detente y pregunta, o documenta el cambio en el mismo PR (afecta al otro integrante).

### Arquitectura y contratos (fuente de verdad)
| Documento | Contenido |
|---|---|
| `docs/architecture/servicios.md` | Servicios, responsables, propiedad de datos, dependencias síncronas |
| `docs/architecture/estados.md` | Máquinas de estado y tabla de transiciones T1–T15 |
| `docs/architecture/reglas-negocio.md` | Umbrales, precios, roles |
| `docs/events/catalogo.md` | Eventos, productores, consumidores, campos de `data`, colas y reglas |
| `docs/api/endpoints.md` | Endpoints de cada servicio, roles y códigos de respuesta |
| `docs/adr/` | Decisiones de arquitectura (ADR-0001, ADR-0002) |

### Stack y convenciones de código
- **Python 3.13**, monorepo con **uv workspace** (`pyproject.toml` raíz). Instalar: `uv sync --all-packages`.
- **Microservicios**: FastAPI, un paquete por servicio en `services/<nombre>/<nombre>/`, con su
  `pyproject.toml` (copiar el de `services/rides/pyproject.toml` cambiando nombre y descripción).
  Añadir el paquete a `known-first-party` en el `pyproject.toml` raíz.
- **Crear la app siempre con** `urbanmove_common.service.create_app(...)` (aporta `/health`, `/ready`,
  correlation id, logs JSON, 503 ante dependencias caídas y arranque del consumidor).
- **Autenticación**: `require_roles(...)`, `ensure_self_or_admin(...)` de `urbanmove_common.auth`.
  Las rutas internas exigen `Role.SERVICE`.
- **Persistencia**: una tabla DynamoDB **propia** por servicio (`dynamodb_table(ENV_VAR, nombre)`).
  Cambios de estado con **escrituras condicionales** (`ConditionExpression`); usar
  `urbanmove_common.dynamo` (`to_dynamo`, `from_dynamo`, `is_condition_failure`).
- **Eventos**: publicar con `build_event(tipo, servicio, data)` + `EventPublisher` *después* de
  persistir, envuelto en try/except que registre el error (ver función `publish` en
  `services/reservations/reservations/main.py`).
- **Consumir eventos**: patrón `make_handlers(repo) -> dict[event_type, handler]` +
  `build_consumer()` con `EventConsumer(cola, handlers)`, pasado a `create_app(consumer_factory=...)`.
  Los handlers deben ser **idempotentes**. Si una operación no lo es por naturaleza (p. ej. restar
  batería), usar `ProcessedEvents` con una tabla `urbanmove-<servicio>-processed`.
- **Llamadas a otros servicios**: `ServiceClient` (timeouts y reintentos) o los clientes tipados de
  `urbanmove_common.clients`. Nunca acceder a la tabla de otro servicio.
- **Lambdas**: `lambdas/<nombre>/` con `pyproject.toml` (miembro del workspace, dependencia
  `urbanmove-common` **sin** el extra `service`), paquete `lambdas/<nombre>/<nombre_con_guiones_bajos>/handler.py`
  (función `handler(event, context)`) y `tests/`. Handler en AWS: `<modulo>.handler.handler`.
  Si se alimentan de SQS, devolver `{"batchItemFailures": [...]}` (fallo parcial de lote).
  Copiar la estructura de `lambdas/reservation-expiry/`. Empaquetar con `scripts/package_lambda.sh`
  y añadirla a `LAMBDAS` en `scripts/deploy_lambdas_local.sh`.
- En Lambdas **no** importar `urbanmove_common.auth`, `correlation` ni `service` (requieren FastAPI):
  usar `tokens`, `context`, `events`, `http`, `consumer`, `logging`, `dynamo`.
- **Comentarios y docstrings** en español, estilo técnico normal.
- **Logs** con `logging.getLogger(SERVICE)`; datos extra en `extra={"extra_fields": {...}}`.

### Tests
- `pytest` + `moto` (`mock_aws`). Utilidades en `urbanmove_common.testing`: `create_table`,
  `FakePublisher`, `auth_header`. El `conftest.py` raíz ya pone credenciales falsas y `JWT_SECRET`.
- Sustituir dependencias con `app.dependency_overrides[...]` y clientes falsos (ver
  `services/reservations/tests/test_reservations.py`).
- Cada servicio/Lambda debe tener tests de: caso feliz, errores de validación, permisos, transiciones
  inválidas (409) e idempotencia de eventos.

### Puertos locales reservados
| 8001 zones | 8002 identity | 8003 profiles | 8004 reservations | 8005 rides | 8006 history |
|---|---|---|---|---|---|
| **8007 inventory** | **8008 availability** | **8009 telemetry** | **8010 maintenance** | **8011 relocation** | **8012 analytics** |
| **8501 app usuarios** | **8502 app mantenimiento** | **8503 dashboard** | 4566 LocalStack | | |

### Integración local (obligatorio en cada fase que añada un servicio)
1. `infra/localstack/init/ready.d/01-bootstrap.sh`: añadir sus tablas (las colas ya existen).
2. `docker-compose.yml`: añadir el servicio (puerto de la tabla anterior) con su
   `CONSUMER_QUEUE` si consume eventos.
3. `.github/workflows/ci.yml`: añadirlo a la matriz `service`.
4. `README.md`: añadirlo a la tabla de servicios.
5. Probarlo con `docker compose up --build` y `curl`.

### Antes de dar la fase por terminada
```bash
uv run ruff check . && uv run ruff format --check .   # lint
uv run pytest                                         # todos los tests, no solo los nuevos
docker compose up -d --build --wait                    # todo levanta en verde
```
- Actualizar `docs/` si cambia algún contrato, y marcar la fase como ✅ en `docs/planificacion.md`.
- Commits pequeños y descriptivos; PR a `main` con el CI en verde.
- **Nunca** versionar credenciales, `.env`, `*.tfstate` ni secretos.

### Restricciones de AWS Academy (fases de despliegue)
- No se pueden crear roles IAM: usar el rol existente **`LabRole`** (y `LabInstanceProfile`).
- Región **us-east-1**. Credenciales temporales (~4 h) en `~/.aws/credentials`.
- Presupuesto 40 $: **nunca NAT Gateway**; subredes públicas; destruir ALB/Fargate al terminar
  cada sesión (`terraform destroy` o `scripts/destroy.sh`).
