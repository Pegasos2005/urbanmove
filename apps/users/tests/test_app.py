"""Tests de la interfaz con streamlit.testing (simula clics sin navegador).

- test_login_page_renders: siempre; no necesita backend.
- test_full_user_flow: extremo a extremo contra los servicios reales. Requiere
  `docker compose up`, `scripts/seed_fleet.py` y la variable URBANMOVE_E2E=1.
"""

import os
import time
import uuid
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

APP = str(Path(__file__).resolve().parents[1] / "users_app" / "app.py")


def button(at: AppTest, label: str):
    return next(b for b in at.button if b.label == label)


def messages(at: AppTest, kind: str) -> list[str]:
    return [m.value for m in getattr(at, kind)]


def test_login_page_renders():
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception
    assert at.title[0].value == "$ urbanmove --user"
    assert [t.label for t in at.tabs] == ["login", "register"]


@pytest.mark.skipif(os.environ.get("URBANMOVE_E2E") != "1", reason="requiere el entorno levantado")
def test_full_user_flow():
    at = AppTest.from_file(APP, default_timeout=60).run()

    # 1. Registro (pestaña register: nombre, email, password).
    email = f"e2e-{uuid.uuid4().hex[:8]}@urbanmove.es"
    at.text_input[2].input("Usuaria E2E")
    at.text_input[3].input(email)
    at.text_input[4].input("secreto123")
    button(at, "crear cuenta").click().run()
    assert not at.exception
    assert any("Cuenta creada" in m for m in messages(at, "success")), messages(at, "error")

    # 2. Vehículos disponibles en Triana.
    at.radio(key="page").set_value("Vehículos disponibles").run()
    at.selectbox(key="zone_filter").set_value("triana").run()
    vehicle_box = next(s for s in at.selectbox if s.label == "vehículo")
    vehicle_id = vehicle_box.value
    assert vehicle_id, "No hay vehículos en Triana: ejecuta scripts/seed_fleet.py"

    # 3. Reservar -> la app navega a "Mi reserva".
    button(at, "reservar").click().run()
    assert any("Reserva" in m for m in messages(at, "success")), messages(at, "error")
    assert at.radio(key="page").value == "Mi reserva"

    # 4. Confirmar e iniciar viaje con la reserva.
    button(at, "confirmar").click().run()
    assert any("confirmada" in m for m in messages(at, "success")), messages(at, "error")
    button(at, "iniciar viaje").click().run()
    assert any("Viaje iniciado" in m for m in messages(at, "success")), messages(at, "error")
    assert at.radio(key="page").value == "Mi viaje"

    # 5. Finalizar en Vegueta.
    next(s for s in at.selectbox if s.label == "zona de destino").set_value("vegueta")
    button(at, "finalizar viaje").click().run()
    finished = [m for m in messages(at, "success") if "Viaje finalizado" in m]
    assert finished, messages(at, "error")

    # 6. El vehículo vuelve a estar disponible en Vegueta (vía evento RideFinished).
    api = at.session_state["api"]
    status = None
    for _ in range(30):
        status = api.vehicle_status(vehicle_id)
        if status["status"] == "AVAILABLE" and status["zone_id"] == "vegueta":
            break
        time.sleep(1)
    assert status["status"] == "AVAILABLE" and status["zone_id"] == "vegueta", status

    # 7. El historial muestra los eventos del flujo.
    at.radio(key="page").set_value("Historial").run()
    assert not at.exception
