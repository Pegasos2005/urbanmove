# Fase 06 — App web de usuarios ✅

| | |
|---|---|
| **Responsable** | Tomás |
| **Fechas** | 30 nov – 1 dic |
| **Rama** | `fase-06-app-usuarios` |
| **Depende de** | Fases 02 y 03 |
| **Estado** | Completada el 30 nov |

## Objetivo

Interfaz web sencilla para el usuario final que cubra todo el **flujo de usuario** de la demo
(enunciado 3.1 y 11.1). Estilo funcional y limpio, **cercano a una CLI**: formularios, tablas y
mensajes claros; sin diseño elaborado.

## Leer antes

- `docs/fases/README.md`
- `docs/api/endpoints.md` — identity, profiles, zones, availability, reservations, rides, history
- Enunciado, secciones 3.1 y 11.1

## Tareas

### 1. Estructura
- `apps/users/` con `app.py` (Streamlit), `api.py` (cliente HTTP con `httpx`: URLs por variables de
  entorno `IDENTITY_URL`, `PROFILES_URL`, … y token en `st.session_state`), `pyproject.toml`
  (miembro del workspace) y `Dockerfile` propio.
- `docker-compose.yml`: servicio `app-users` en el puerto **8501**.
- Envía un `X-Correlation-ID` nuevo por cada acción del usuario y lo muestra en pantalla
  (útil para la demo de trazabilidad).

### 2. Pantallas (barra lateral para navegar)
| Pantalla | Funcionalidad |
|---|---|
| Acceso | Registro y login; tras login, guardar token y `user_id` |
| Mi perfil | Ver y editar nombre, teléfono, tipo de vehículo preferido, zona habitual |
| Vehículos disponibles | Selector de zona (lista de `/zones`), filtro por tipo, tabla de disponibles; mapa simple con `st.map` de los centros de zona |
| Mi reserva | Reservar un vehículo de la tabla; ver reserva activa con cuenta atrás hasta `expires_at`; confirmar / cancelar |
| Mi viaje | Iniciar viaje (con la reserva activa o un vehículo libre); finalizar eligiendo zona de destino; mostrar duración y coste; aviso si `zone_validated=false` |
| Historial | Tablas de reservas y viajes (`/reservations`, `/rides`) y línea temporal de eventos (`/history/users/{id}`) |

- Errores: mostrar el `detail` del servicio (409, 503…) con `st.error`, nunca un traceback.

### 3. Tests
- Tests de `api.py` con `httpx.MockTransport` (login, reservar, manejo de 409/503).

## Criterios de aceptación

- [x] Con `docker compose up` y `scripts/seed_fleet.py`, el flujo completo de 11.1 se hace solo
      desde la web: registro → ver disponibles en Triana → reservar → iniciar → finalizar en
      Vegueta → ver historial.
- [x] Mensajes claros cuando un servicio no está disponible (parar `history` y abrir Historial).
- [x] Capturas de cada pantalla en `docs/evidencias/app-usuarios/` (para el informe).
- [x] Lint y tests en verde (local).
- [ ] CI en verde (pendiente del push).

## Resultado

- `apps/users/`: `users_app/api.py` (cliente HTTP, sin dependencias de `libs/common`: la app solo usa
  las APIs públicas) y `users_app/app.py` (Streamlit, tema de terminal en `.streamlit/config.toml`).
- Tests: 9 del cliente (`httpx.MockTransport`), 1 de humo de la interfaz y 1 extremo a extremo con
  `streamlit.testing.AppTest` que pulsa los botones de la app contra los servicios reales
  (`URBANMOVE_E2E=1`): registro → reservar en Triana → confirmar → iniciar → finalizar en Vegueta →
  el vehículo vuelve a `AVAILABLE` en Vegueta.
- Con `history` parado, la app muestra `✗ [history] 503 · El servicio no responde` sin romperse.
- Capturas tomadas con Chromium real (Playwright) en `docs/evidencias/app-usuarios/`.
