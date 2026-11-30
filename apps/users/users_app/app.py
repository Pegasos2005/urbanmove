"""App web de usuarios finales (Streamlit).

Ejecutar en local:  uv run streamlit run apps/users/users_app/app.py
Las URLs de los servicios se configuran con variables de entorno (ver `api.ServiceUrls`).
"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pandas as pd
import streamlit as st

from users_app.api import ApiError, UrbanMoveAPI, seconds_until

st.set_page_config(page_title="UrbanMove · usuarios", page_icon="🚲", layout="wide")

PAGES = ["Vehículos disponibles", "Mi reserva", "Mi viaje", "Historial", "Mi perfil"]
TYPE_LABEL = {"BIKE": "bici", "SCOOTER": "patinete"}


# ----------------------------------------------------------------------------- utilidades


def get_api() -> UrbanMoveAPI:
    if "api" not in st.session_state:
        st.session_state.api = UrbanMoveAPI()
    return st.session_state.api


def flash(kind: str, message: str) -> None:
    """Mensaje que sobrevive a un st.rerun() y se muestra en la siguiente ejecución."""
    st.session_state.setdefault("flash", []).append((kind, message))


def show_flash() -> None:
    for kind, message in st.session_state.pop("flash", []):
        getattr(st, kind)(message)


def trace_caption() -> None:
    cid = get_api().last_correlation_id
    if cid:
        st.caption(f"correlation_id: `{cid}`")


def act(fn: Callable, *args: Any, ok: str | Callable[[Any], str] | None = None, **kwargs: Any):
    """Ejecuta una acción del usuario y guarda el resultado como mensaje flash."""
    api = get_api()
    try:
        result = fn(*args, **kwargs)
    except ApiError as exc:
        flash(
            "error", f"✗ [{exc.service}] {exc.status} · {exc.detail}  \n`{api.last_correlation_id}`"
        )
        return None
    if ok:
        message = ok(result) if callable(ok) else ok
        flash("success", f"✓ {message}  \n`{api.last_correlation_id}`")
    return result


def load(fn: Callable, *args: Any, quiet_404: bool = False, **kwargs: Any):
    """Carga datos para pintar la página; muestra el error en línea."""
    try:
        return fn(*args, **kwargs)
    except ApiError as exc:
        if not (quiet_404 and exc.status == 404):
            st.error(f"✗ [{exc.service}] {exc.status} · {exc.detail}")
        return None


def go_to(page: str) -> None:
    st.session_state.goto = page
    st.rerun()


def zones() -> list[dict[str, Any]]:
    if "zones" not in st.session_state:
        st.session_state.zones = load(get_api().zones) or []
    return st.session_state.zones


def zone_name(zone_id: str | None) -> str:
    names = {z["zone_id"]: z["name"] for z in zones()}
    return names.get(zone_id, zone_id or "—")


def mmss(seconds: int) -> str:
    seconds = max(0, seconds)
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def kv_table(data: dict[str, Any], keys: list[str]) -> None:
    rows = [{"campo": k, "valor": "—" if data.get(k) is None else str(data.get(k))} for k in keys]
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")


# ----------------------------------------------------------------------------- acceso


def page_login() -> None:
    st.title("$ urbanmove --user")
    st.caption("Bicicletas y patinetes eléctricos · Las Palmas de Gran Canaria")
    show_flash()
    api = get_api()
    tab_login, tab_register = st.tabs(["login", "register"])
    with tab_login, st.form("login"):
        email = st.text_input("email")
        password = st.text_input("password", type="password")
        if st.form_submit_button("entrar", type="primary") and act(
            api.login, email, password, ok=lambda u: f"Sesión iniciada como {u['name']}"
        ):
            st.rerun()
    with tab_register, st.form("register"):
        name = st.text_input("nombre")
        email = st.text_input("email ")
        password = st.text_input("password (mín. 8)", type="password")
        if st.form_submit_button("crear cuenta", type="primary") and act(
            api.register, email, name, password, ok=lambda u: f"Cuenta creada. Hola, {u['name']}"
        ):
            st.rerun()


# ----------------------------------------------------------------------------- páginas


def page_available() -> None:
    st.header("$ vehicles --available")
    api = get_api()
    zone_list = zones()
    if not zone_list:
        st.warning("No se pudieron cargar las zonas.")
        return
    ids = [z["zone_id"] for z in zone_list]
    col_zone, col_type = st.columns([2, 1])
    zone_id = col_zone.selectbox("zona", ids, format_func=zone_name, key="zone_filter")
    vtype = col_type.radio(
        "tipo",
        ["todos", "BIKE", "SCOOTER"],
        horizontal=True,
        format_func=lambda t: TYPE_LABEL.get(t, t),
    )

    col_map, col_list = st.columns([1, 1])
    with col_map:
        df = pd.DataFrame(
            {
                "lat": [z["center"]["lat"] for z in zone_list],
                "lon": [z["center"]["lon"] for z in zone_list],
                "color": ["#3ddc84" if z["zone_id"] == zone_id else "#5c6370" for z in zone_list],
                "size": [z["radius_m"] / 3 for z in zone_list],
            }
        )
        st.map(df, latitude="lat", longitude="lon", color="color", size="size", zoom=12)

    with col_list:
        vehicles = load(api.available, zone_id, None if vtype == "todos" else vtype) or []
        trace_caption()
        st.write(f"**{len(vehicles)}** disponibles en {zone_name(zone_id)}")
        if vehicles:
            st.dataframe(
                pd.DataFrame(vehicles)[["vehicle_id", "vehicle_type", "zone_id"]],
                hide_index=True,
                width="stretch",
            )
            choice = st.selectbox("vehículo", [v["vehicle_id"] for v in vehicles])
            c1, c2 = st.columns(2)
            if c1.button("reservar", type="primary", width="stretch"):
                result = act(
                    api.reserve, choice, ok=lambda r: f"Reserva {r['reservation_id'][:8]} creada"
                )
                go_to("Mi reserva" if result else "Vehículos disponibles")
            if c2.button("usar ahora (sin reserva)", width="stretch"):
                result = act(api.start_ride, choice, ok="Viaje iniciado")
                go_to("Mi viaje" if result else "Vehículos disponibles")


@st.fragment(run_every="1s")
def countdown(expires_at: str, label: str) -> None:
    remaining = seconds_until(expires_at)
    if remaining > 0:
        st.metric(label, mmss(remaining))
    else:
        st.metric(label, "00:00")
        st.caption("Caducada: la Lambda reservation-expiry la liberará en breve.")


def page_reservation() -> None:
    st.header("$ reservation --active")
    api = get_api()
    reservation = load(api.active_reservation)
    trace_caption()
    if reservation is None:
        st.info("No tienes ninguna reserva activa.")
        if st.button("ver vehículos disponibles"):
            go_to("Vehículos disponibles")
        return

    col_info, col_timer = st.columns([2, 1])
    with col_info:
        kv_table(
            {**reservation, "zone": zone_name(reservation["zone_id"])},
            [
                "reservation_id",
                "status",
                "vehicle_id",
                "vehicle_type",
                "zone",
                "created_at",
                "confirmed_at",
                "expires_at",
            ],
        )
    with col_timer:
        countdown(reservation["expires_at"], "caduca en")

    rid = reservation["reservation_id"]
    c1, c2, c3 = st.columns(3)
    if reservation["status"] == "PENDING" and c1.button("confirmar", width="stretch"):
        act(api.confirm, rid, ok="Reserva confirmada (10 min más para iniciar el viaje)")
        st.rerun()
    if c2.button("iniciar viaje", type="primary", width="stretch"):
        result = act(api.start_ride, reservation["vehicle_id"], rid, ok="Viaje iniciado")
        go_to("Mi viaje" if result else "Mi reserva")
    if c3.button("cancelar", width="stretch"):
        act(api.cancel, rid, ok="Reserva cancelada; el vehículo vuelve a estar disponible")
        st.rerun()


@st.fragment(run_every="1s")
def ride_timer(started_at: str) -> None:
    st.metric("tiempo de viaje", mmss(-seconds_until(started_at)))


def page_ride() -> None:
    st.header("$ ride --current")
    api = get_api()

    last = st.session_state.pop("last_ride", None)
    if last:
        st.subheader("último viaje")
        kv_table(
            {
                **last,
                "origen": zone_name(last.get("origin_zone_id")),
                "destino": zone_name(last.get("destination_zone_id")),
            },
            [
                "ride_id",
                "vehicle_id",
                "origen",
                "destino",
                "duration_min",
                "distance_km",
                "cost_eur",
            ],
        )
        if last.get("zone_validated") is False:
            st.warning(
                "La zona de destino no se pudo validar (servicio de zonas no disponible). "
                "El viaje se ha finalizado igualmente."
            )

    ride = load(api.active_ride)
    trace_caption()
    if ride is None:
        st.info("No tienes ningún viaje en curso.")
        reservation = load(api.active_reservation)
        if reservation and st.button(
            f"iniciar viaje con la reserva de {reservation['vehicle_id']}", type="primary"
        ):
            result = act(
                api.start_ride,
                reservation["vehicle_id"],
                reservation["reservation_id"],
                ok="Viaje iniciado",
            )
            go_to("Mi viaje" if result else "Mi reserva")
        with st.form("start_free"):
            vehicle_id = st.text_input("id del vehículo (sin reserva)", placeholder="bike-001")
            if st.form_submit_button("iniciar") and vehicle_id:
                act(api.start_ride, vehicle_id.strip(), ok="Viaje iniciado")
                st.rerun()
        return

    col_info, col_timer = st.columns([2, 1])
    with col_info:
        kv_table(
            {**ride, "origen": zone_name(ride.get("origin_zone_id"))},
            ["ride_id", "vehicle_id", "vehicle_type", "origen", "started_at", "reservation_id"],
        )
    with col_timer:
        ride_timer(ride["started_at"])

    with st.form("finish"):
        destination = st.selectbox(
            "zona de destino", [z["zone_id"] for z in zones()], format_func=zone_name
        )
        distance = st.number_input(
            "distancia (km, 0 = estimar)", min_value=0.0, max_value=200.0, step=0.1
        )
        if st.form_submit_button("finalizar viaje", type="primary"):
            result = act(
                api.finish_ride,
                ride["ride_id"],
                destination,
                distance or None,
                ok=lambda r: f"Viaje finalizado: {r['duration_min']} min · {r['cost_eur']:.2f} €",
            )
            if result:
                st.session_state.last_ride = result
            st.rerun()


def page_history() -> None:
    st.header("$ history")
    api = get_api()
    tab_res, tab_rides, tab_events = st.tabs(["reservas", "viajes", "eventos"])
    with tab_res:
        rows = load(api.reservations)
        if rows:
            st.dataframe(
                pd.DataFrame(rows)[
                    [
                        "created_at",
                        "status",
                        "vehicle_id",
                        "vehicle_type",
                        "zone_id",
                        "reservation_id",
                    ]
                ],
                hide_index=True,
                width="stretch",
            )
        elif rows is not None:
            st.info("Sin reservas.")
    with tab_rides:
        rows = load(api.rides)
        if rows:
            df = pd.DataFrame(rows)
            cols = [
                "started_at",
                "status",
                "vehicle_id",
                "origin_zone_id",
                "destination_zone_id",
                "duration_min",
                "distance_km",
                "cost_eur",
            ]
            st.dataframe(df[[c for c in cols if c in df]], hide_index=True, width="stretch")
            finished = df[df["status"] == "FINISHED"]
            if not finished.empty:
                c1, c2, c3 = st.columns(3)
                c1.metric("viajes", len(finished))
                c2.metric("minutos", int(finished["duration_min"].sum()))
                c3.metric("gastado", f"{finished['cost_eur'].sum():.2f} €")
        elif rows is not None:
            st.info("Sin viajes.")
    with tab_events:
        rows = load(api.history)
        trace_caption()
        if rows:
            st.dataframe(
                pd.DataFrame(
                    {
                        "timestamp": [r["timestamp"] for r in rows],
                        "evento": [r["event_type"] for r in rows],
                        "origen": [r["source"] for r in rows],
                        "correlation_id": [r["correlation_id"] for r in rows],
                    }
                ),
                hide_index=True,
                width="stretch",
            )
        elif rows is not None:
            st.info("Sin eventos (el historial puede tardar unos segundos en actualizarse).")


def page_profile() -> None:
    st.header("$ profile")
    api = get_api()
    profile = load(api.profile, quiet_404=True)
    trace_caption()
    if profile is None:
        st.info(
            "Tu perfil todavía no existe: se crea de forma asíncrona al procesar el evento "
            "UserRegistered. Recarga en unos segundos."
        )
        if st.button("recargar"):
            st.rerun()
        return
    kv_table(
        profile,
        [
            "user_id",
            "name",
            "email",
            "phone",
            "preferred_vehicle_type",
            "home_zone_id",
            "created_at",
        ],
    )
    zone_ids = [""] + [z["zone_id"] for z in zones()]
    types = ["", "BIKE", "SCOOTER"]
    with st.form("profile"):
        name = st.text_input("nombre", value=profile["name"])
        phone = st.text_input("teléfono", value=profile.get("phone") or "")
        vtype = st.selectbox(
            "tipo preferido",
            types,
            index=types.index(profile.get("preferred_vehicle_type") or ""),
            format_func=lambda t: TYPE_LABEL.get(t, "—"),
        )
        home = st.selectbox(
            "zona habitual",
            zone_ids,
            index=zone_ids.index(profile.get("home_zone_id") or "")
            if (profile.get("home_zone_id") or "") in zone_ids
            else 0,
            format_func=lambda z: zone_name(z) if z else "—",
        )
        if st.form_submit_button("guardar", type="primary"):
            act(
                api.update_profile,
                name=name,
                phone=phone,
                preferred_vehicle_type=vtype or None,
                home_zone_id=home or None,
                ok="Perfil actualizado",
            )
            st.rerun()


# ----------------------------------------------------------------------------- main


def main() -> None:
    api = get_api()
    if not api.logged_in:
        page_login()
        return

    if "goto" in st.session_state:
        st.session_state.page = st.session_state.pop("goto")

    with st.sidebar:
        st.markdown(f"**{api.user['name']}**  \n`{api.user['email']}`")
        page = st.radio("menú", PAGES, key="page", label_visibility="collapsed")
        st.divider()
        if st.button("recargar datos", width="stretch"):
            st.session_state.pop("zones", None)
            st.rerun()
        if st.button("cerrar sesión", width="stretch"):
            api.logout()
            for key in ("zones", "page", "last_ride"):
                st.session_state.pop(key, None)
            st.rerun()
        st.caption(datetime.now(UTC).strftime("%H:%M:%S UTC"))

    show_flash()
    {
        "Vehículos disponibles": page_available,
        "Mi reserva": page_reservation,
        "Mi viaje": page_ride,
        "Historial": page_history,
        "Mi perfil": page_profile,
    }[page]()


main()
