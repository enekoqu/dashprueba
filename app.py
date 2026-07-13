# =============================================================================
# app.py — MITMA Dashboard v2.1
# =============================================================================
# Ejecutar con: streamlit run app.py
#
# Flujo GTFS (nuevo):
#   1. Usuario sube ZIP GTFS
#   2. App detecta municipios cubiertos por las paradas (spatial join)
#   3. App carga MITMA de esa zona automáticamente
#   4. Pestaña "Red GTFS": mapa de líneas + paradas + expediciones
#   5. Pestaña "Brechas": cruce MITMA vs GTFS por distrito

import sys, os
sys.path.insert(0, os.path.dirname(__file__))

import streamlit as st
import pandas as pd
import numpy as np
import plotly.graph_objects as go
import plotly.express as px
import json, re as _re, zipfile
from datetime import date, timedelta

from config import MAX_FLOWS_MAPA
from feeds import (
    get_provincia_codigo, municipios_de_provincia, PROVINCIAS,
)
from utils.loader import (
    cargar_geometrias, cargar_od_raw, _filtrar_por_zona,
    aplicar_filtros_avanzados, join_od_centroides,
)
from utils import analisis, mapas
from utils.loader_distritos import (
    cargar_od_distritos, cargar_geometria_distritos,
    join_od_distritos, resumen_distritos,
    top_od_distritos, perfil_horario_distrito,
)
from utils.loader_gtfs import (
    cargar_gtfs_zip, detectar_municipios, asignar_distritos,
    construir_od_gtfs, shapes_a_geodataframe,
)
from utils.analisis_gtfs import (
    resumen_oferta,
)

# ─────────────────────────────────────────────────────────────────────────────
# CONFIGURACIÓN
# ─────────────────────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="Dashboard Análisis de Movilidad",
    page_icon="🗺️",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.title("🚌 Dashboard Análisis de Movilidad")
st.caption("Demanda (telefonía móvil) + Oferta (GTFS)")

# ─────────────────────────────────────────────────────────────────────────────
# GEOMETRÍAS — carga única por sesión
# ─────────────────────────────────────────────────────────────────────────────
@st.cache_resource(show_spinner="Cargando geometrías de municipios...")
def _geo_municipios():
    return cargar_geometrias()

@st.cache_resource(show_spinner="Cargando geometrías de distritos...")
def _geo_distritos():
    return cargar_geometria_distritos()

gdf_zones         = _geo_municipios()
gdf_distritos_all = _geo_distritos()

# ─────────────────────────────────────────────────────────────────────────────
# HELPER CACHEADO — preparación de datos para la pestaña Evolución
# Evita rehacer copy + to_datetime + reemplazos en cada rerun (p.ej. al mover
# el multiselect de pares O-D). Solo se recalcula si cambia df_od.
# ─────────────────────────────────────────────────────────────────────────────
@st.cache_data(show_spinner=False)
def _preparar_evol(df_od):
    df_evol = df_od.copy()

    _col_ori = "id_origin" if "id_origin" in df_evol.columns else "origen"
    _col_dst = "id_destination" if "id_destination" in df_evol.columns else "destino"
    _col_date = "date" if "date" in df_evol.columns else "fecha"

    df_evol["_date"]     = pd.to_datetime(df_evol[_col_date].astype(str))
    df_evol["mes"]       = df_evol["_date"].dt.to_period("M").astype(str)
    df_evol["mes_label"] = df_evol["_date"].dt.strftime("%b %Y")
    df_evol["semana"]    = df_evol["_date"].dt.isocalendar().week.astype(int)
    df_evol["dow"]       = df_evol["_date"].dt.weekday
    df_evol["dow_label"] = df_evol["_date"].dt.strftime("%a")

    _MESES_ES = {"Jan":"Ene","Feb":"Feb","Mar":"Mar","Apr":"Abr","May":"May","Jun":"Jun",
                 "Jul":"Jul","Aug":"Ago","Sep":"Sep","Oct":"Oct","Nov":"Nov","Dec":"Dic"}
    df_evol["mes_label"] = df_evol["mes_label"].replace(_MESES_ES, regex=True)

    _DIAS_ES = {"Mon":"Lun","Tue":"Mar","Wed":"Mié","Thu":"Jue","Fri":"Vie","Sat":"Sáb","Sun":"Dom"}
    df_evol["dow_label"] = df_evol["dow_label"].replace(_DIAS_ES, regex=True)

    df_evol["tipo_dia_evol"] = df_evol["dow"].map(
        lambda d: "Laborable" if d < 5 else ("Sábado" if d == 5 else "Domingo/Festivo")
    )

    # Reusar prefijos precomputados si existen
    if "_o5" in df_evol.columns:
        df_evol["_ori5"] = df_evol["_o5"].astype(str)
        df_evol["_dst5"] = df_evol["_d5"].astype(str)
    else:
        df_evol["_ori5"] = df_evol[_col_ori].str[:5]
        df_evol["_dst5"] = df_evol[_col_dst].str[:5]

    return df_evol

# ─────────────────────────────────────────────────────────────────────────────
# SIDEBAR
# ─────────────────────────────────────────────────────────────────────────────
with st.sidebar:
    st.header("⚙️ Configuración")

    # ── GTFS — va PRIMERO porque define el ámbito si se sube ─────────────────
    st.subheader("1. GTFS (opcional)")
    gtfs_file = st.file_uploader(
        "Sube un ZIP GTFS",
        type=["zip"],
        help=(
            "Si subes un GTFS, la app detecta automáticamente los municipios "
            "cubiertos y carga los datos MITMA de esa zona. "
            "El selector de ámbito manual queda desactivado."
        ),
    )

    st.divider()

    # ── ÁMBITO GEOGRÁFICO — solo activo si no hay GTFS ───────────────────────
    st.subheader("2. Ámbito geográfico")

    if gtfs_file is not None:
        st.info("📡 Ámbito detectado automáticamente desde el GTFS.")
        modo_seleccion        = "GTFS"
        codigos_seleccionados = []
        label_ambito          = "Detectando desde GTFS…"
        modo_distritos        = False
        cod_zoom              = None
        municipio_zoom        = ""

        # ── Filtrar líneas — siempre visible cuando hay GTFS ─────────────────
        _lineas_disponibles = st.session_state.get("gtfs_lineas_disponibles", [])
        if _lineas_disponibles:
            sel_lineas_gtfs = st.multiselect(
                "Filtrar líneas",
                options=_lineas_disponibles,
                default=_lineas_disponibles,
                key="ms_lineas_gtfs",
            )
            st.session_state["gtfs_lineas_sel"] = sel_lineas_gtfs
        else:
            st.session_state["gtfs_lineas_sel"] = []

        # ── Tipo de servicio — siempre visible cuando hay GTFS ───────────────
        _servicios_disponibles = st.session_state.get("gtfs_servicios_disponibles", [])
        if _servicios_disponibles:
            sel_servicios_gtfs = st.multiselect(
                "Tipo de servicio",
                options=_servicios_disponibles,
                default=_servicios_disponibles,
                key="ms_servicios_gtfs",
            )
            st.session_state["gtfs_servicios_sel"] = sel_servicios_gtfs
            # Caption con resumen
            if sel_servicios_gtfs:
                _svc_map_disp = st.session_state.get("gtfs_servicio_to_svc_ids", {})
                _n_svc = sum(len(_svc_map_disp.get(lbl, [lbl])) for lbl in sel_servicios_gtfs)
                st.caption(f"{_n_svc} service_ids en {len(sel_servicios_gtfs)} grupo(s)")
        else:
            st.session_state["gtfs_servicios_sel"] = []

        # Selector de refinamiento — disponible una vez que el GTFS ha sido procesado
        muns_detectados = st.session_state.get("gtfs_municipios_detectados", [])
        if muns_detectados:
            nombres_muns_gtfs = dict(sorted({
                gdf_zones[gdf_zones["id_base"] == cod]["name"].values[0]: cod
                for cod in muns_detectados
                if len(gdf_zones[gdf_zones["id_base"] == cod]) > 0
            }.items()))

            sel_muns_gtfs = st.multiselect(
                "Refinar municipios",
                options=list(nombres_muns_gtfs.keys()),
                default=list(nombres_muns_gtfs.keys()),
                key="ms_muns_gtfs",
                help=(
                    f"El GTFS cubre {len(muns_detectados)} municipios. "
                    "Deselecciona los que no te interesen para acotar el análisis."
                ),
            )
            st.session_state["gtfs_muns_refinados"] = [
                nombres_muns_gtfs[n] for n in sel_muns_gtfs
            ] if sel_muns_gtfs else muns_detectados
        else:
            st.caption("Procesando feed para detectar municipios…")
    else:
        modo_seleccion = st.radio(
            "Tipo de selección",
            ["Municipio (distritos)", "Provincia"],
            index=0,
            key="radio_seleccion",
        )

        codigos_seleccionados = []
        label_ambito          = ""
        modo_distritos        = False
        cod_zoom              = None
        municipio_zoom        = ""

        if modo_seleccion == "Municipio (distritos)":
            provincia_filtro = st.selectbox(
                "Filtrar por provincia", ["(todas)"] + list(PROVINCIAS.keys())
            )
            gdf_prov = (
                municipios_de_provincia(get_provincia_codigo(provincia_filtro), gdf_zones)
                if provincia_filtro != "(todas)" else gdf_zones
            )
            opciones_muns = (
                gdf_prov[["id_base", "name"]]
                .drop_duplicates("id_base").dropna(subset=["name"]).sort_values("name")
            )
            opciones_dict = dict(zip(opciones_muns["name"], opciones_muns["id_base"]))
            seleccion_nombres = st.multiselect(
                "Municipios", options=list(opciones_dict.keys()),
                placeholder="Busca y selecciona municipios...",
            )
            codigos_seleccionados = [opciones_dict[n] for n in seleccion_nombres]
            label_ambito = ", ".join(seleccion_nombres[:3]) + ("..." if len(seleccion_nombres) > 3 else "")
            if codigos_seleccionados:
                modo_distritos = True
                cod_zoom       = codigos_seleccionados
                municipio_zoom = label_ambito

        elif modo_seleccion == "Provincia":
            provincia = st.selectbox("Provincia", list(PROVINCIAS.keys()))
            codigos_seleccionados = [f"PROVINCIA:{get_provincia_codigo(provincia)}"]
            label_ambito = provincia
            st.caption("Vista a nivel municipio.")

    with st.expander("🔍 Códigos seleccionados", expanded=False):
        st.write(codigos_seleccionados)

    st.divider()

    # ── PERIODO ───────────────────────────────────────────────────────────────
    st.subheader("3. Periodo de análisis")

    # Año de referencia (ajustar según datos disponibles)
    anio_ref = st.selectbox(
        "Año", [2025, 2024, 2023], index=0, key="sel_anio",
    )

    fecha_sel = st.date_input(
        "Día a analizar",
        value=date(anio_ref, 3, 5),
        min_value=date(anio_ref, 1, 1),
        max_value=date(anio_ref, 12, 31),
        key="di_dia",
    )
    fecha_inicio = fecha_sel
    fecha_fin    = fecha_sel

    # ── Aviso del día activo ──────────────────────────────────────────────────
    # NO es un filtro: solo informa de qué día tienes cargado, para evitar
    # confusiones (antes el filtro de tipo de día podía vaciar el resultado).
    _DIAS_SEM = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
    _dow = fecha_sel.weekday()
    _tipo_dia_nombre = "laborable" if _dow < 5 else ("sábado" if _dow == 5 else "domingo/festivo")
    dia_activo_label = f"{_DIAS_SEM[_dow]} · {_tipo_dia_nombre}"
    st.info(f"📅 **{fecha_sel.strftime('%d/%m/%Y')}** — {dia_activo_label}")

    # El día seleccionado ya define el tipo; no se filtra por tipo de día.
    tipo_dia = "Todos"

    st.divider()

    # ── FILTROS AVANZADOS (siempre visibles) ──────────────────────────────────
    st.markdown("### 🔧 Filtros avanzados")
    with st.container():

        # Toggle principal — el más útil para análisis interurbano
        excluir_intra_municipio = st.toggle(
            "Excluir flujos intra-municipio",
            value=True,
            help="Elimina flows entre distritos del mismo municipio (mismos 5 primeros dígitos del ID). "
                 "Reduce el ruido de movilidad urbana y deja visible el tráfico interurbano.",
        )

        st.markdown("**Dirección de flujos**")
        filtro_flujos = st.radio(
            "",
            [
                "Todos",
                "Solo entradas al ámbito",
                "Solo salidas del ámbito",
                "Solo flujos internos",
            ],
            index=0,
            label_visibility="collapsed",
        )

        st.markdown("**Umbrales**")
        dist_max_km    = st.slider("Distancia máxima O-D (km)", 0, 500, 200, 10)
        min_viajes_par = st.slider("Mínimo viajes por par OD",  0, 500,  20, 10)

    st.divider()

# ─────────────────────────────────────────────────────────────────────────────
# PROCESAMIENTO GTFS — cacheado por bytes del fichero
# Se ejecuta UNA SOLA VEZ por fichero subido. Cualquier cambio de widget
# posterior reutiliza el resultado en memoria sin reprocesar.
# ─────────────────────────────────────────────────────────────────────────────
feed_gtfs        = None
gdf_stops_gtfs   = None
df_od_gtfs       = None
gdf_shapes_gtfs  = None
od_trips_gtfs    = pd.DataFrame()   # trips con hora salida — extraído explícito del cache
gtfs_activo      = False
kpis_gtfs        = {}
municipios_gtfs  = []
_mapa_stop_mun_cached = {}          # OPT: stop_id → municipio (pre-calculado en cache)
_trip_mun_seq_cached  = {}          # OPT: trip_id → [mun1, mun2, ...] (pre-calculado en cache)

@st.cache_data(show_spinner="Procesando GTFS… (solo la primera vez)")
def _procesar_gtfs(zip_bytes: bytes):
    feed       = cargar_gtfs_zip(zip_bytes)
    muns       = detectar_municipios(feed, gdf_zones)
    if not muns:
        return None, None, None, None, None, [], {}, {}
    gdf_dist_f = gdf_distritos_all[gdf_distritos_all["id_municipio"].isin(muns)].copy()
    gdf_stops  = asignar_distritos(feed, gdf_dist_f)
    df_od      = construir_od_gtfs(feed, gdf_stops)
    # Extraer od_trips ANTES de que el cache serialice el DataFrame
    # (los atributos personalizados como _od_trips se pierden en serialización)
    od_trips   = getattr(df_od, "_od_trips", pd.DataFrame())
    gdf_shapes = shapes_a_geodataframe(feed)

    # ── OPT: Pre-calcular mapa stop→municipio y trip→municipios_seq ──────
    # Esto es costoso (itera sobre todos los stop_times) pero solo se hace 1 vez
    _mapa_stop_mun = {}
    if gdf_stops is not None and "stop_id" in gdf_stops.columns and "distrito_id" in gdf_stops.columns:
        for _, _s in gdf_stops[["stop_id", "distrito_id"]].dropna().drop_duplicates("stop_id").iterrows():
            _did = str(_s["distrito_id"]).replace("_AM", "").strip()
            _mapa_stop_mun[_s["stop_id"]] = _did[:5]  # nivel municipio

    _trip_mun_seq = {}  # trip_id → [mun1, mun2, ...] (nivel municipio)
    st_feed = feed.get("stop_times", pd.DataFrame())
    if not st_feed.empty and _mapa_stop_mun:
        import pandas as _pd
        _st = st_feed.copy()
        _st["stop_sequence"] = _pd.to_numeric(_st["stop_sequence"], errors="coerce")
        _st = _st.dropna(subset=["stop_sequence"]).sort_values(["trip_id", "stop_sequence"])
        _st["_mun"] = _st["stop_id"].map(_mapa_stop_mun)
        for tid, grp in _st.dropna(subset=["_mun"]).groupby("trip_id"):
            seq = []
            for m in grp["_mun"].tolist():
                if not seq or seq[-1] != m:
                    seq.append(m)
            _trip_mun_seq[tid] = seq

    return gdf_stops, df_od, gdf_shapes, feed, od_trips, muns, _mapa_stop_mun, _trip_mun_seq

if gtfs_file is not None:
    try:
        zip_bytes = gtfs_file.read()
        gdf_stops_gtfs, df_od_gtfs, gdf_shapes_gtfs, feed_gtfs, od_trips_gtfs, municipios_gtfs, _mapa_stop_mun_cached, _trip_mun_seq_cached = _procesar_gtfs(zip_bytes)

        if not municipios_gtfs or municipios_gtfs is None:
            st.error(
                "❌ No se pudo detectar ningún municipio MITMA en el GTFS. "
                "Verifica que las coordenadas de paradas estén en España."
            )
            st.stop()

        n_paradas     = len(gdf_stops_gtfs) if gdf_stops_gtfs is not None else 0
        n_asignadas   = gdf_stops_gtfs["distrito_id"].notna().sum() if gdf_stops_gtfs is not None and "distrito_id" in gdf_stops_gtfs.columns else 0
        pct_asignadas = round(n_asignadas / max(n_paradas, 1) * 100, 1)

        if df_od_gtfs is None or df_od_gtfs.empty:
            st.warning(
                f"⚠️ El GTFS cubre {len(municipios_gtfs)} municipios "
                f"({n_asignadas}/{n_paradas} paradas asignadas, {pct_asignadas}%), "
                "pero no generó expediciones entre distritos distintos."
            )
        else:
            n_exp   = int(df_od_gtfs["n_expediciones"].sum())
            n_rutas = df_od_gtfs["route_id"].nunique() if "route_id" in df_od_gtfs.columns else "—"
            st.success(
                f"✅ GTFS procesado — {n_exp:,} expediciones · "
                f"{n_rutas} rutas · "
                f"{n_asignadas}/{n_paradas} paradas en distritos ({pct_asignadas}%) · "
                f"{len(municipios_gtfs)} municipios"
            )
            gtfs_activo = True
            kpis_gtfs   = resumen_oferta(df_od_gtfs, gdf_stops_gtfs)

            # FIX v2.2: mostrar diagnóstico de trips descartados
            _diag = getattr(df_od_gtfs, "_diagnostico", None)
            if _diag and (_diag.get("trips_sin_distrito", 0) > 0 or _diag.get("trips_intra_distrito", 0) > 0):
                with st.expander("🔍 Diagnóstico GTFS — trips descartados", expanded=False):
                    d1, d2, d3 = st.columns(3)
                    d1.metric("Trips en stop_times", _diag.get("trips_total", "?"))
                    d2.metric("Sin distrito MITMA",  _diag.get("trips_sin_distrito", 0))
                    d3.metric("Intra-distrito",      _diag.get("trips_intra_distrito", 0))

                    _routes_raw = feed_gtfs.get("routes", pd.DataFrame()) if feed_gtfs else pd.DataFrame()
                    _rn_map = dict(zip(
                        _routes_raw["route_id"],
                        _routes_raw.get("route_short_name", _routes_raw.get("route_id", ""))
                    )) if not _routes_raw.empty and "route_id" in _routes_raw.columns else {}

                    _rp = _diag.get("rutas_perdidas", {})
                    if _rp:
                        st.markdown("**Rutas con trips sin distrito** (todas sus paradas fuera de MITMA):")
                        _df_rp = pd.DataFrame([
                            {"Ruta": _rn_map.get(rid, rid), "route_id": rid, "Trips perdidos": n}
                            for rid, n in sorted(_rp.items(), key=lambda x: -x[1])
                        ])
                        st.dataframe(_df_rp, use_container_width=True, hide_index=True)

                    _ri = _diag.get("rutas_intra", {})
                    if _ri:
                        st.markdown("**Rutas con trips intra-distrito** (origen == destino):")
                        _df_ri = pd.DataFrame([
                            {"Ruta": _rn_map.get(rid, rid), "route_id": rid, "Trips intra": n}
                            for rid, n in sorted(_ri.items(), key=lambda x: -x[1])
                        ])
                        st.dataframe(_df_ri, use_container_width=True, hide_index=True)

        # Ámbito definido por el GTFS — refinamiento se hace en el sidebar sección 2
        # st.session_state["gtfs_municipios_detectados"] guarda los municipios para
        # que el selector del sidebar pueda acceder a ellos en la siguiente re-ejecución
        st.session_state["gtfs_municipios_detectados"] = municipios_gtfs

        # ── Poblar session_state con líneas y servicios disponibles ──────────
        if feed_gtfs is not None:
            _routes_feed = feed_gtfs.get("routes", pd.DataFrame())
            _trips_feed  = feed_gtfs.get("trips",  pd.DataFrame())

            # Líneas disponibles (route_short_name, fallback a route_id)
            if not _routes_feed.empty and "route_id" in _routes_feed.columns:
                if "route_short_name" in _routes_feed.columns:
                    _rnames = _routes_feed["route_short_name"].fillna(_routes_feed["route_id"])
                else:
                    _rnames = _routes_feed["route_id"]
                st.session_state["gtfs_lineas_disponibles"] = sorted(_rnames.dropna().unique().tolist())
                # Mapa nombre → route_id(s) para filtrar después
                _r_df = _routes_feed.copy()
                _r_df["_label"] = _rnames
                st.session_state["gtfs_linea_to_route_ids"] = (
                    _r_df.groupby("_label")["route_id"].apply(list).to_dict()
                )
            else:
                st.session_state["gtfs_lineas_disponibles"] = []
                st.session_state["gtfs_linea_to_route_ids"] = {}

            # Servicios disponibles — etiquetas sintéticas desde calendar.txt
            if not _trips_feed.empty and "service_id" in _trips_feed.columns:
                _svc_ids_all = _trips_feed["service_id"].dropna().unique().tolist()
                # Intentar cargar calendar.txt para derivar etiquetas legibles
                _cal_feed = pd.DataFrame()
                try:
                    import io as _io_cal
                    with zipfile.ZipFile(_io_cal.BytesIO(zip_bytes)) as _zf_cal:
                        if "calendar.txt" in _zf_cal.namelist():
                            _cal_feed = pd.read_csv(_zf_cal.open("calendar.txt"), dtype=str)
                except Exception:
                    pass

                if not _cal_feed.empty and "service_id" in _cal_feed.columns:
                    _days_cols = ["monday","tuesday","wednesday","thursday","friday","saturday","sunday"]
                    _day_initials = ["L","M","X","J","V","S","D"]
                    _day_shortcuts = {
                        "1111111": "Diario", "1111100": "L-V", "0000011": "S-D",
                        "1111110": "L-S",
                    }
                    _cal_sub = _cal_feed[_cal_feed["service_id"].isin(_svc_ids_all)].copy()

                    def _svc_label(row):
                        pattern = "".join(str(row.get(d, "0")) for d in _days_cols)
                        day_lbl = _day_shortcuts.get(pattern, None)
                        if day_lbl is None:
                            day_lbl = "+".join(
                                ini for ini, bit in zip(_day_initials, pattern) if bit == "1"
                            ) or "Sin días"
                        try:
                            from datetime import datetime as _dtc
                            sd = _dtc.strptime(str(row.get("start_date","")), "%Y%m%d")
                            ed = _dtc.strptime(str(row.get("end_date","")),   "%Y%m%d")
                            span = (ed - sd).days
                            if span > 300:
                                rng = "Anual"
                            elif sd.month in (6,7) and ed.month in (8,9):
                                rng = "Verano"
                            elif span < 60:
                                rng = f"{sd.strftime('%d/%m')}–{ed.strftime('%d/%m')}"
                            else:
                                rng = f"{sd.strftime('%d/%m')}–{ed.strftime('%d/%m')}"
                        except Exception:
                            rng = "?"
                        return f"{day_lbl} ({rng})"

                    _cal_sub["_label"] = _cal_sub.apply(_svc_label, axis=1)
                    _svc_label_map = _cal_sub.groupby("_label")["service_id"].apply(list).to_dict()
                    st.session_state["gtfs_servicios_disponibles"] = sorted(_svc_label_map.keys())
                    st.session_state["gtfs_servicio_to_svc_ids"]   = _svc_label_map
                else:
                    # Fallback: service_ids crudos
                    st.session_state["gtfs_servicios_disponibles"] = sorted(_svc_ids_all)
                    st.session_state["gtfs_servicio_to_svc_ids"]   = {s: [s] for s in _svc_ids_all}
            else:
                st.session_state["gtfs_servicios_disponibles"] = []
                st.session_state["gtfs_servicio_to_svc_ids"]   = {}

        # ── Aplicar filtros de líneas y servicios del sidebar ────────────────
        _sel_lineas    = st.session_state.get("gtfs_lineas_sel", [])
        _sel_servicios = st.session_state.get("gtfs_servicios_sel", [])
        _linea_to_rids = st.session_state.get("gtfs_linea_to_route_ids", {})

        # Construir set de route_ids seleccionados
        if _sel_lineas and _linea_to_rids:
            _route_ids_sel = set()
            for lbl in _sel_lineas:
                _route_ids_sel.update(_linea_to_rids.get(lbl, []))
        else:
            _route_ids_sel = None  # None = sin filtro (todas)

        # Construir set de service_ids seleccionados (resolver etiquetas → IDs)
        if _sel_servicios:
            _svc_map = st.session_state.get("gtfs_servicio_to_svc_ids", {})
            _service_ids_sel = set()
            for _lbl in _sel_servicios:
                _service_ids_sel.update(_svc_map.get(_lbl, [_lbl]))
        else:
            _service_ids_sel = None

        # Filtrar df_od_gtfs por líneas
        if _route_ids_sel is not None and df_od_gtfs is not None and not df_od_gtfs.empty:
            if "route_id" in df_od_gtfs.columns:
                df_od_gtfs = df_od_gtfs[df_od_gtfs["route_id"].isin(_route_ids_sel)].copy()

        # Filtrar od_trips_gtfs por líneas Y servicios
        if od_trips_gtfs is not None and not od_trips_gtfs.empty:
            if _route_ids_sel is not None and "route_id" in od_trips_gtfs.columns:
                od_trips_gtfs = od_trips_gtfs[od_trips_gtfs["route_id"].isin(_route_ids_sel)].copy()

            # Filtrar por servicio: necesitamos trip_id → service_id desde trips.txt
            if _service_ids_sel is not None and feed_gtfs is not None:
                _trips_svc = feed_gtfs.get("trips", pd.DataFrame())
                if not _trips_svc.empty and "service_id" in _trips_svc.columns:
                    _trip_ids_svc = set(
                        _trips_svc[_trips_svc["service_id"].isin(_service_ids_sel)]["trip_id"].tolist()
                    )
                    if "trip_id" in od_trips_gtfs.columns:
                        od_trips_gtfs = od_trips_gtfs[od_trips_gtfs["trip_id"].isin(_trip_ids_svc)].copy()

        # Filtrar df_od_gtfs por servicio (reagrupar desde od_trips filtrado)
        if _service_ids_sel is not None and od_trips_gtfs is not None and not od_trips_gtfs.empty:
            if "route_id" in od_trips_gtfs.columns:
                df_od_gtfs = (
                    od_trips_gtfs.groupby(["id_origin", "id_destination", "route_id"])
                    ["trip_id"].nunique()
                    .reset_index(name="n_expediciones")
                    .sort_values("n_expediciones", ascending=False)
                )
                # Reañadir route_short_name
                _routes_feed2 = feed_gtfs.get("routes", pd.DataFrame()) if feed_gtfs else pd.DataFrame()
                if not _routes_feed2.empty and "route_short_name" in _routes_feed2.columns:
                    df_od_gtfs = df_od_gtfs.merge(
                        _routes_feed2[["route_id", "route_short_name"]].drop_duplicates("route_id"),
                        on="route_id", how="left"
                    )
                    df_od_gtfs["route_short_name"] = df_od_gtfs["route_short_name"].fillna(df_od_gtfs["route_id"])
                else:
                    df_od_gtfs["route_short_name"] = df_od_gtfs["route_id"]

        # Filtrar shapes por líneas seleccionadas
        if _route_ids_sel is not None and gdf_shapes_gtfs is not None and not gdf_shapes_gtfs.empty:
            if "route_ids" in gdf_shapes_gtfs.columns:
                gdf_shapes_gtfs = gdf_shapes_gtfs[
                    gdf_shapes_gtfs["route_ids"].apply(
                        lambda ids: bool(set(ids) & _route_ids_sel) if isinstance(ids, list) else False
                    )
                ].copy()

        # Recalcular KPIs con datos filtrados
        if gtfs_activo and df_od_gtfs is not None and not df_od_gtfs.empty:
            kpis_gtfs = resumen_oferta(df_od_gtfs, gdf_stops_gtfs)

        # Leer selección refinada del sidebar (o usar todos si aún no se ha seleccionado)
        codigos_refinados     = st.session_state.get("gtfs_muns_refinados", municipios_gtfs)
        if not codigos_refinados:
            codigos_refinados = municipios_gtfs
        codigos_seleccionados = codigos_refinados
        label_ambito          = f"GTFS ({len(codigos_refinados)} municipios)"
        modo_distritos        = True
        cod_zoom              = codigos_refinados
        municipio_zoom        = label_ambito

    except Exception as e:
            st.error(f"Error procesando GTFS: {e}")
            import traceback
            st.code(traceback.format_exc())
            st.stop()

# ─────────────────────────────────────────────────────────────────────────────
# GUARDIA — sin ámbito
# ─────────────────────────────────────────────────────────────────────────────
if not codigos_seleccionados:
    st.info("👈 Sube un GTFS o selecciona un ámbito geográfico para empezar.")
    st.stop()

# ─────────────────────────────────────────────────────────────────────────────
# CARGA + FILTRADO MITMA — TODO CACHEADO
# El filtrado pesado vive DENTRO de funciones cacheadas, keyed por
# (fechas, códigos, filtros). Solo se recalcula cuando cambia un filtro real,
# no en cada rerun de un widget ni al navegar entre pestañas.
# ─────────────────────────────────────────────────────────────────────────────
fi_str = fecha_inicio.strftime("%Y-%m-%d")
ff_str = fecha_fin.strftime("%Y-%m-%d")

@st.cache_data(show_spinner="Cargando datos MITMA…")
def _od_raw(fi, ff):
    # Carga ligera: NO tocar las 68M filas con operaciones de string aquí.
    return cargar_od_raw(fi, ff)


@st.cache_data(show_spinner="Aplicando filtros…")
def _od_filtrado(fi, ff, codigos_tuple, min_viajes, dist_max,
                 filtro_dir, excluir_intra, tipo_d):
    """Pipeline completo de filtrado, cacheado por TODOS los parámetros."""
    df = _od_raw(fi, ff)
    codigos = list(codigos_tuple)

    # 1. Filtro por zona — reduce a un df pequeño ANTES de cualquier str op pesado
    df = _filtrar_por_zona(df, codigos)
    if df.empty:
        return df

    # 2. Filtros avanzados (min viajes, distancia)
    df = aplicar_filtros_avanzados(
        df, codigos,
        tipo_flujo="Todos los flujos que tocan el ámbito",
        min_viajes=min_viajes,
        gdf_zones=gdf_zones,
        dist_max_km=dist_max,
    )
    if df.empty:
        return df

    # Precomputar prefijos AHORA, sobre el df ya reducido (rápido)
    df = df.copy()
    df["_o5"] = df["id_origin"].astype(str).str[:5]
    df["_d5"] = df["id_destination"].astype(str).str[:5]

    # 3. Filtro dirección
    cod_set = set(c[:5] for c in codigos if not c.startswith("PROVINCIA:"))
    if filtro_dir == "Solo entradas al ámbito":
        df = df[df["_d5"].isin(cod_set)].copy()
    elif filtro_dir == "Solo salidas del ámbito":
        df = df[df["_o5"].isin(cod_set)].copy()
    elif filtro_dir == "Solo flujos internos":
        df = df[df["_o5"].isin(cod_set) & df["_d5"].isin(cod_set)].copy()

    # 4. Intra-municipio
    if excluir_intra:
        df = df[df["_o5"] != df["_d5"]].copy()

    # 5. Tipo de día
    df = analisis.clasificar_tipo_dia(df)
    if tipo_d != "Todos":
        df = analisis.filtrar_tipo_dia(df, tipo_d)

    return df


try:
    df_od = _od_filtrado(
        fi_str, ff_str, tuple(sorted(codigos_seleccionados)),
        min_viajes_par, dist_max_km,
        filtro_flujos, excluir_intra_municipio, tipo_dia,
    )
except Exception as e:
    st.error(f"Error al cargar datos MITMA: {e}")
    st.stop()

if df_od.empty:
    st.warning("No hay datos MITMA para el periodo y ámbito seleccionados.")
    st.stop()

# ─────────────────────────────────────────────────────────────────────────────
# BANNER KPIs
# ─────────────────────────────────────────────────────────────────────────────
kpis = analisis.resumen_global(df_od)
c1, c2, c3, c4 = st.columns(4)
c1.metric("Total viajes",      f"{kpis['total_viajes']:,.0f}")
c2.metric("Días analizados",   kpis["n_dias"])
c3.metric("Hora punta",        f"{kpis['hora_punta']}:00h")
c4.metric("Dist. media viaje",
          f"{kpis['distancia_media_km']:.1f} km" if kpis["distancia_media_km"] else "—")
st.divider()

# ─────────────────────────────────────────────────────────────────────────────
# CARGA DATOS DISTRITOS
# Separado en dos capas:
#   1. _cargar_distritos_raw() — cacheada por (fecha, municipios). Solo se
#      ejecuta cuando cambian las fechas o el ámbito. Nunca por widgets.
#   2. Filtros (tipo_dia, intra-municipio, distancia…) — rápidos, sin cache.
# ─────────────────────────────────────────────────────────────────────────────
df_od_distritos      = None
df_od_join_distritos = None
gdf_mun_distritos    = None

@st.cache_data(show_spinner="Cargando distritos…")
def _cargar_distritos_raw(fi, ff, codigos_tuple):
    return cargar_od_distritos(fi, ff, list(codigos_tuple))

if modo_distritos and cod_zoom:
    try:
        df_od_dist_raw, gdf_mun_distritos = _cargar_distritos_raw(
            fi_str, ff_str, tuple(sorted(cod_zoom))
        )

        if df_od_dist_raw.empty or gdf_mun_distritos.empty:
            st.warning("Sin datos de distrito para este periodo.")
            modo_distritos = False
        else:
            # ── Filtros ligeros (sin cache, instantáneos) ─────────────────────
            df_od_distritos = df_od_dist_raw.copy()

            if "hour" in df_od_distritos.columns:
                df_od_distritos = df_od_distritos[df_od_distritos["hour"] >= 0]

            df_od_distritos = analisis.clasificar_tipo_dia(df_od_distritos)
            if tipo_dia != "Todos":
                df_od_distritos = analisis.filtrar_tipo_dia(df_od_distritos, tipo_dia)

            if min_viajes_par > 0:
                pares_ok = (
                    df_od_distritos.groupby(["id_origin","id_destination"])["n_trips"]
                    .sum().reset_index()
                )
                pares_ok = pares_ok[pares_ok["n_trips"] >= min_viajes_par][["id_origin","id_destination"]]
                df_od_distritos = df_od_distritos.merge(pares_ok, on=["id_origin","id_destination"], how="inner")

            if excluir_intra_municipio:
                df_od_distritos = df_od_distritos[
                    df_od_distritos["id_origin"].str[:5] != df_od_distritos["id_destination"].str[:5]
                ]

            if filtro_flujos == "Solo entradas al ámbito":
                ids_amb = set(gdf_mun_distritos["id"].tolist())
                df_od_distritos = df_od_distritos[df_od_distritos["id_destination"].isin(ids_amb)]
            elif filtro_flujos == "Solo salidas del ámbito":
                ids_amb = set(gdf_mun_distritos["id"].tolist())
                df_od_distritos = df_od_distritos[df_od_distritos["id_origin"].isin(ids_amb)]
            elif filtro_flujos == "Solo flujos internos":
                ids_amb = set(gdf_mun_distritos["id"].tolist())
                df_od_distritos = df_od_distritos[
                    df_od_distritos["id_origin"].isin(ids_amb) &
                    df_od_distritos["id_destination"].isin(ids_amb)
                ]

            if dist_max_km and dist_max_km < 500:
                cent = gdf_mun_distritos[["id","lon","lat"]].copy()
                df_od_distritos = df_od_distritos.merge(cent.rename(columns={"id":"id_origin","lon":"_lo","lat":"_la"}), on="id_origin", how="left")
                df_od_distritos = df_od_distritos.merge(cent.rename(columns={"id":"id_destination","lon":"_ld","lat":"_latd"}), on="id_destination", how="left")
                df_od_distritos["_dist"] = np.sqrt(((df_od_distritos["_la"]-df_od_distritos["_latd"])*111)**2 + ((df_od_distritos["_lo"]-df_od_distritos["_ld"])*111*np.cos(np.radians(df_od_distritos["_la"])))**2)
                df_od_distritos = df_od_distritos[df_od_distritos["_dist"] <= dist_max_km]
                df_od_distritos = df_od_distritos.drop(columns=["_lo","_la","_ld","_latd","_dist"], errors="ignore")

            df_od_distritos      = df_od_distritos.copy()
            df_od_join_distritos = join_od_distritos(df_od_distritos, gdf_mun_distritos)
            n_dias_d = df_od_distritos["date"].nunique() if "date" in df_od_distritos.columns else 1
            st.info(f"**🔍 {municipio_zoom}** — {len(gdf_mun_distritos)} distritos · {len(df_od_distritos):,} registros · {n_dias_d} día(s)")
    except Exception as e:
        st.warning(f"No se pudieron cargar datos de distritos: {e}")
        modo_distritos = False

# ─────────────────────────────────────────────────────────────────────────────
# PESTAÑAS
# ─────────────────────────────────────────────────────────────────────────────
tabs_labels = ["📊 Resumen", "🗺️ Mapa flujos", "📋 Matriz OD"]
if gtfs_activo:
    tabs_labels += ["🚌 Red GTFS", "🔬 Diagnóstico GTFS", "⚠️ Brechas"]
tabs_labels.append("ℹ️ Info")

tabs    = st.tabs(tabs_labels)
tab_map = {lbl: tab for lbl, tab in zip(tabs_labels, tabs)}

tab_resumen    = tab_map["📊 Resumen"]
tab_mapa       = tab_map["🗺️ Mapa flujos"]
tab_od         = tab_map["📋 Matriz OD"]
tab_info       = tab_map["ℹ️ Info"]
tab_red        = tab_map.get("🚌 Red GTFS")
tab_diagnostico = tab_map.get("🔬 Diagnóstico GTFS")
tab_brechas    = tab_map.get("⚠️ Brechas")

# ═════════════════════════════════════════════════════════════════════════════
# TAB RESUMEN
# ═════════════════════════════════════════════════════════════════════════════
with tab_resumen:
    st.subheader(f"Resumen — {label_ambito}")
    st.caption(f"{fecha_sel.strftime('%d/%m/%Y')} · {dia_activo_label}")

    st.markdown("#### Top destinos por volumen")
    st.plotly_chart(mapas.grafico_top_destinos(df_od, gdf_zones, n=10), use_container_width=True)

    st.markdown("#### Top pares OD")
    df_top = analisis.top_od(df_od, n=20)
    nombres = gdf_zones[["id_base","name"]].drop_duplicates("id_base")
    df_top["origin_base"] = df_top["id_origin"].str[:5]
    df_top["dest_base"]   = df_top["id_destination"].str[:5]
    df_top = df_top.merge(nombres.rename(columns={"id_base":"origin_base","name":"Origen"}), on="origin_base", how="left")
    df_top = df_top.merge(nombres.rename(columns={"id_base":"dest_base",  "name":"Destino"}), on="dest_base",   how="left")
    st.dataframe(df_top[["Origen","Destino","n_trips"]].rename(columns={"n_trips":"Viajes estimados"}), use_container_width=True, hide_index=True)

# ═════════════════════════════════════════════════════════════════════════════
# TAB MAPA FLUJOS
# ═════════════════════════════════════════════════════════════════════════════
with tab_mapa:
    st.subheader("Mapa de flujos OD")

    if modo_distritos and df_od_join_distritos is not None:
        nombres_d = gdf_mun_distritos.set_index("id")["name"].to_dict() if "name" in gdf_mun_distritos.columns else {}

        col_ctrl, col_mapa_d = st.columns([1, 3])

        with col_ctrl:
            top_flows_d = st.slider("Top flows", 10, 100, 40, 10, key="sl_top_d")
            escala_log_d = st.checkbox("Escala logarítmica", True, key="chk_log_d")

            mostrar_gtfs_mapa = False
            if gtfs_activo:
                st.markdown("---")
                mostrar_gtfs_mapa = st.checkbox("Superponer red GTFS", True, key="chk_gtfs_mapa")

            st.markdown("---")
            todos_ids = sorted(gdf_mun_distritos["id"].tolist())
            municipios_en_gdf = gdf_mun_distritos["id_municipio"].unique().tolist()
            opciones_mapa = {}
            for mun_cod in sorted(municipios_en_gdf):
                ids_mun = gdf_mun_distritos[gdf_mun_distritos["id_municipio"] == mun_cod]["id"].tolist()
                nombre_mun = nombres_d.get(ids_mun[0], ids_mun[0])
                nombre_mun_base = _re.sub(r"\s*distrito\s*\d+","", nombre_mun, flags=_re.IGNORECASE).strip()
                if len(ids_mun) > 1:
                    opciones_mapa[f"▣ {nombre_mun_base} (agregado)"] = {"tipo":"municipio","ids":ids_mun,"cod":mun_cod,"nombre":nombre_mun_base}
                for did in sorted(ids_mun):
                    opciones_mapa[nombres_d.get(did, did)] = {"tipo":"distrito","ids":[did],"cod":did,"nombre":nombres_d.get(did,did)}

            sel_mapa = st.multiselect("Distritos visibles", options=list(opciones_mapa.keys()), default=list(opciones_mapa.keys()), key="ms_dist_mapa")

            ids_visibles = []
            centroides_agregados = {}
            for lbl in sel_mapa:
                info = opciones_mapa[lbl]
                if info["tipo"] == "municipio":
                    sub   = gdf_mun_distritos[gdf_mun_distritos["id_municipio"] == info["cod"]]
                    agg_id = f"AGG_{info['cod']}"
                    centroides_agregados[agg_id] = {"lon":sub["lon"].mean(),"lat":sub["lat"].mean(),"nombre":info["nombre"],"ids":info["ids"]}
                    ids_visibles.extend(info["ids"])
                else:
                    ids_visibles.extend(info["ids"])
            ids_visibles  = list(set(ids_visibles)) if ids_visibles else todos_ids
            opciones_dist = {nombres_d.get(i,i): i for i in todos_ids}

        with col_mapa_d:
            od_filtrada = df_od_join_distritos[
                df_od_join_distritos["id_origin"].isin(ids_visibles) &
                df_od_join_distritos["id_destination"].isin(ids_visibles)
            ]
            od_valid = od_filtrada.dropna(subset=["lon_orig","lat_orig","lon_dest","lat_dest"])

            def _remap(id_val):
                for agg_id, info in centroides_agregados.items():
                    if id_val in info["ids"]: return agg_id
                return id_val

            cent_base = gdf_mun_distritos[gdf_mun_distritos["id"].isin(ids_visibles)][["id","lon","lat"]].copy()
            cent_base["id_plot"] = cent_base["id"].apply(_remap)
            cent_plot = cent_base.groupby("id_plot")[["lon","lat"]].mean().reset_index()
            cent_plot["nombre"] = cent_plot["id_plot"].apply(lambda x: centroides_agregados[x]["nombre"] if x in centroides_agregados else nombres_d.get(x,x))
            cent_dict = cent_plot.set_index("id_plot")[["lon","lat","nombre"]].to_dict("index")

            od_r = od_valid.copy()
            od_r["id_orig_plot"] = od_r["id_origin"].apply(_remap)
            od_r["id_dest_plot"] = od_r["id_destination"].apply(_remap)
            for col_src, col_dst in [("lon_orig","lon_orig_p"),("lat_orig","lat_orig_p"),("lon_dest","lon_dest_p"),("lat_dest","lat_dest_p")]:
                key = "lon" if "lon" in col_src else "lat"
                id_key = "id_orig_plot" if "orig" in col_src else "id_dest_plot"
                od_r[col_dst] = od_r[id_key].map(lambda x: cent_dict.get(x,{}).get(key))

            g_cols = ["id_orig_plot","id_dest_plot","lon_orig_p","lat_orig_p","lon_dest_p","lat_dest_p"]
            flows_d = od_r.groupby(g_cols)["n_trips"].sum().reset_index()
            color_flow = "rgba(30,120,220,0.5)"

            flows_d = flows_d.rename(columns={"id_orig_plot":"id_origin","id_dest_plot":"id_destination","lon_orig_p":"lon_orig","lat_orig_p":"lat_orig","lon_dest_p":"lon_dest","lat_dest_p":"lat_dest"}).sort_values("n_trips",ascending=False).head(top_flows_d)

            if escala_log_d:
                flows_d["grosor"] = np.log1p(flows_d["n_trips"])
            else:
                flows_d["grosor"] = flows_d["n_trips"]
            g_min,g_max = flows_d["grosor"].min(), flows_d["grosor"].max()
            flows_d["width"] = 1 + 7*(flows_d["grosor"]-g_min)/max(g_max-g_min,1)

            def _nombre_t(id_val):
                if id_val in centroides_agregados: return centroides_agregados[id_val]["nombre"]+" (total)"
                return nombres_d.get(id_val, id_val)

            fig_d = go.Figure()

            # Capa 1: polígonos distritos
            gdf_vis = gdf_mun_distritos[gdf_mun_distritos["id"].isin(ids_visibles)].copy()
            if not gdf_vis.empty:
                geojson_dist = json.loads(gdf_vis.to_json())
                fig_d.add_trace(go.Choroplethmapbox(
                    geojson=geojson_dist, locations=gdf_vis.index,
                    z=[1]*len(gdf_vis),
                    colorscale=[[0,"rgba(160,160,160,0.18)"],[1,"rgba(160,160,160,0.18)"]],
                    showscale=False, marker=dict(line=dict(width=1.5,color="rgba(80,80,80,0.5)")),
                    hoverinfo="skip",
                ))

            # Capa 2: red GTFS (shapes)
            if mostrar_gtfs_mapa and gdf_shapes_gtfs is not None and not gdf_shapes_gtfs.empty:
                leyenda_gtfs_añadida = False
                for _, row in gdf_shapes_gtfs.iterrows():
                    coords = list(row["geometry"].coords)
                    color  = row.get("route_color") or "rgba(255,140,0,0.75)"
                    if not str(color).startswith("#") and not str(color).startswith("rgba"):
                        color = f"#{color}" if len(str(color))==6 else "rgba(255,140,0,0.75)"
                    fig_d.add_trace(go.Scattermapbox(
                        lon=[c[0] for c in coords], lat=[c[1] for c in coords],
                        mode="lines", line=dict(width=2, color=color),
                        name=row.get("route_names","GTFS"),
                        legendgroup="gtfs", showlegend=not leyenda_gtfs_añadida,
                        hovertemplate=f"🚌 {row.get('route_names','')}<extra></extra>",
                    ))
                    leyenda_gtfs_añadida = True

            # Capa 3: flows MITMA
            for _, row in flows_d.iterrows():
                fig_d.add_trace(go.Scattermapbox(
                    lon=[row["lon_orig"],row["lon_dest"]], lat=[row["lat_orig"],row["lat_dest"]],
                    mode="lines", line=dict(width=row["width"], color=color_flow),
                    hoverinfo="text",
                    text=f"{_nombre_t(row['id_origin'])} → {_nombre_t(row['id_destination'])}: {row['n_trips']:,.0f} viajes",
                    showlegend=False,
                ))

            # Capa 4: centroides
            lons_c = [v["lon"] for v in cent_dict.values()]
            lats_c = [v["lat"] for v in cent_dict.values()]
            noms_c = [v["nombre"] for v in cent_dict.values()]
            sizes  = [18 if k.startswith("AGG_") else 12 for k in cent_dict]
            cols_c = ["#c0392b" if k.startswith("AGG_") else "#1e4fa0" for k in cent_dict]

            fig_d.add_trace(go.Scattermapbox(lon=lons_c,lat=lats_c,mode="markers",marker=dict(size=[s+8 for s in sizes],color="white",opacity=0.9),hoverinfo="skip",showlegend=False))
            fig_d.add_trace(go.Scattermapbox(lon=lons_c,lat=lats_c,mode="markers",marker=dict(size=sizes,color=cols_c,opacity=0.95),hoverinfo="text",hovertext=noms_c,showlegend=False))
            fig_d.add_trace(go.Scattermapbox(lon=lons_c,lat=lats_c,mode="text",text=noms_c,textposition="top center",textfont=dict(size=11,color="#1a1a1a"),hoverinfo="skip",showlegend=False))

            fig_d.update_layout(
                mapbox=dict(style="carto-positron",center=dict(lat=gdf_vis.geometry.centroid.y.mean() if not gdf_vis.empty else 40.4, lon=gdf_vis.geometry.centroid.x.mean() if not gdf_vis.empty else -3.7),zoom=11),
                height=600, margin=dict(l=0,r=0,t=0,b=0),
                legend=dict(orientation="h",y=1.02,x=0),
            )
            st.plotly_chart(fig_d, use_container_width=True, config={"scrollZoom":True})

        # Tabla flows + curvograma
        st.markdown("---")
        opciones_par = {f"{_nombre_t(r['id_origin'])} → {_nombre_t(r['id_destination'])}": (r["id_origin"],r["id_destination"]) for _,r in flows_d.iterrows()}
        col_tod, col_curv = st.columns(2)
        with col_tod:
            st.markdown(f"**Top {top_flows_d} flows**")
            df_top_d = flows_d[["id_origin","id_destination","n_trips"]].copy()
            df_top_d["Origen"]  = df_top_d["id_origin"].apply(_nombre_t)
            df_top_d["Destino"] = df_top_d["id_destination"].apply(_nombre_t)
            df_top_d["Viajes"]  = df_top_d["n_trips"].round(0).astype(int)
            st.dataframe(df_top_d[["Origen","Destino","Viajes"]], use_container_width=True, hide_index=True)

        with col_curv:
            st.markdown("**Curvograma OD**")
            paleta = ["#1F77B4","#FF7F0E","#2CA02C","#D62728","#9467BD","#8C564B","#E377C2","#7F7F7F"]
            pares_elegidos = st.multiselect("OD", list(opciones_par.keys()), default=[list(opciones_par.keys())[0]] if opciones_par else [], key="ms_pares_od", max_selections=8)
            if pares_elegidos:
                fig_par = go.Figure()
                for i, lbl_par in enumerate(pares_elegidos):
                    orig_id,dest_id = opciones_par[lbl_par]
                    origs = centroides_agregados[orig_id]["ids"] if orig_id in centroides_agregados else [orig_id]
                    dests = centroides_agregados[dest_id]["ids"] if dest_id in centroides_agregados else [dest_id]
                    df_p  = df_od_distritos[df_od_distritos["id_origin"].isin(origs) & df_od_distritos["id_destination"].isin(dests)]
                    if not df_p.empty:
                        ph = df_p[df_p["hour"]>=0].groupby("hour")["n_trips"].sum().reset_index()
                        fig_par.add_trace(go.Scatter(x=ph["hour"],y=ph["n_trips"],name=lbl_par[:30],mode="lines+markers",line=dict(color=paleta[i%len(paleta)],width=2),marker=dict(size=4)))
                fig_par.update_layout(height=360,xaxis=dict(tickmode="linear",dtick=1,range=[0,23]),xaxis_title="Hora",yaxis_title="Viajes",legend=dict(orientation="h",yanchor="bottom",y=1.02,x=0,font=dict(size=10)),margin=dict(l=0,r=0,t=40,b=0))
                st.plotly_chart(fig_par, use_container_width=True)

        st.markdown("---")
        col_res, col_perf = st.columns(2)
        with col_res:
            st.markdown("**Resumen por distrito**")
            st.dataframe(resumen_distritos(df_od_distritos, gdf_mun_distritos), use_container_width=True, hide_index=True)
        with col_perf:
            st.markdown("**Perfil horario por distrito**")
            nombre_perfil   = st.selectbox("Distrito", list(opciones_dist.keys()), key="sel_dist_perfil")
            distrito_perfil = opciones_dist[nombre_perfil]
            perfil_d = perfil_horario_distrito(df_od_distritos, distrito_perfil)
            if not perfil_d.empty:
                fig_zona = go.Figure()
                fig_zona.add_trace(go.Scatter(x=perfil_d["hour"],y=perfil_d["salidas"],name="Salidas",line=dict(color="#EF4444",width=2)))
                fig_zona.add_trace(go.Scatter(x=perfil_d["hour"],y=perfil_d["entradas"],name="Entradas",line=dict(color="#3B82F6",width=2)))
                fig_zona.update_layout(height=320,xaxis=dict(tickmode="linear",dtick=1),legend=dict(orientation="h",yanchor="bottom",y=1.02,x=0),margin=dict(l=0,r=0,t=10,b=0))
                st.plotly_chart(fig_zona, use_container_width=True)

    else:
        st.caption(f"Vista rápida — top {MAX_FLOWS_MAPA} flujos entre municipios")
        df_coords = join_od_centroides(analisis.top_od(df_od, n=MAX_FLOWS_MAPA*2), gdf_zones)
        st.plotly_chart(mapas.mapa_flujos(df_coords, titulo=f"Flujos OD — {label_ambito}"), use_container_width=True, config={"scrollZoom":True})
        df_gen = df_od.copy()
        df_gen["origin_base"] = df_gen["id_origin"].str[:5]
        gen = df_gen.groupby("origin_base")["n_trips"].sum().reset_index()
        gen.columns = ["id_base","n_trips"]
        gdf_foco = gdf_zones[gdf_zones["id_base"].isin(gen["id_base"])]
        if not gdf_foco.empty:
            st.plotly_chart(mapas.mapa_choropleth(gdf_foco, gen, titulo="Generación de viajes"), use_container_width=True, config={"scrollZoom":True})

# ═════════════════════════════════════════════════════════════════════════════
# TAB MATRIZ OD
# ═════════════════════════════════════════════════════════════════════════════
with tab_od:
    st.subheader("Matriz origen-destino")
    if modo_distritos and df_od_distritos is not None:
        top_d = top_od_distritos(df_od_distritos, top_n=20, gdf_mun=gdf_mun_distritos)
        if not top_d.empty:
            col_o = "nombre_origen"  if "nombre_origen"  in top_d.columns else "id_origin"
            col_d = "nombre_destino" if "nombre_destino" in top_d.columns else "id_destination"
            pivot_d = top_d.pivot_table(index=col_o,columns=col_d,values="n_trips",aggfunc="sum").fillna(0)
            st.plotly_chart(px.imshow(pivot_d,color_continuous_scale="Blues",title="Heatmap OD — distritos",height=500).update_layout(template="plotly_white"), use_container_width=True)
            st.dataframe(top_d, use_container_width=True, hide_index=True)
    else:
        df_mat = analisis.matriz_od(df_od, gdf_zones, top_n_municipios=12)
        if not df_mat.empty:
            st.plotly_chart(px.imshow(df_mat,color_continuous_scale="Blues",title="Heatmap OD — municipios",height=500).update_layout(template="plotly_white"), use_container_width=True)
        st.dataframe(analisis.top_od(df_od, n=50), use_container_width=True, hide_index=True)

# ═════════════════════════════════════════════════════════════════════════════
# TAB RED GTFS
# ═════════════════════════════════════════════════════════════════════════════
if gtfs_activo and tab_red is not None:
    with tab_red:
        st.subheader("Red GTFS — oferta de transporte")

        # KPIs
        c1,c2,c3,c4 = st.columns(4)
        c1.metric("Expediciones",   f"{kpis_gtfs.get('n_expediciones_total',0):,}")
        c2.metric("Rutas",          kpis_gtfs.get("n_rutas",0))
        c3.metric("Paradas",        kpis_gtfs.get("n_paradas",0))
        c4.metric("Asignadas a distritos", f"{kpis_gtfs.get('pct_paradas_asignadas',0):.0f}%")

        st.markdown("---")

        # Mapa de la red GTFS
        st.markdown("#### Mapa de la red")
        col_ctrl_gtfs, col_mapa_gtfs = st.columns([1,3])

        with col_ctrl_gtfs:
            # Selector de rutas
            if "route_short_name" in df_od_gtfs.columns:
                rutas_disponibles = sorted(df_od_gtfs["route_short_name"].dropna().unique().tolist())
            elif "route_id" in df_od_gtfs.columns:
                rutas_disponibles = sorted(df_od_gtfs["route_id"].dropna().unique().tolist())
            else:
                rutas_disponibles = []

            rutas_sel = st.multiselect(
                "Filtrar rutas",
                options=rutas_disponibles,
                default=rutas_disponibles[:10] if len(rutas_disponibles) > 10 else rutas_disponibles,
                key="ms_rutas_gtfs",
            )
            mostrar_paradas = st.checkbox("Mostrar paradas", value=True, key="chk_paradas_gtfs")
            solo_asignadas  = st.checkbox("Solo paradas con distrito asignado", value=False, key="chk_solo_asig")

        with col_mapa_gtfs:
            fig_red = go.Figure()

            # Calcular centro del mapa desde paradas
            if gdf_stops_gtfs is not None and not gdf_stops_gtfs.empty:
                centro_lat = float(gdf_stops_gtfs["stop_lat"].median())
                centro_lon = float(gdf_stops_gtfs["stop_lon"].median())
            else:
                centro_lat, centro_lon = 40.4, -3.7

            # Shapes filtradas por ruta seleccionada
            if gdf_shapes_gtfs is not None and not gdf_shapes_gtfs.empty:
                gdf_sh_filtrado = gdf_shapes_gtfs.copy()
                if rutas_sel and "route_names" in gdf_sh_filtrado.columns:
                    # FIX v2.2: exact match en vez de substring
                    # Antes: "2" matcheaba "12", "20", "32"...
                    _rutas_set = set(rutas_sel)
                    gdf_sh_filtrado = gdf_sh_filtrado[
                        gdf_sh_filtrado["route_names"].apply(
                            lambda rns: bool(
                                _rutas_set & set(str(rns).split(", "))
                            ) if pd.notna(rns) else False
                        )
                    ]

                colores_usados = {}
                for _, row in gdf_sh_filtrado.iterrows():
                    coords = list(row["geometry"].coords)
                    color  = row.get("route_color") or None
                    rname  = str(row.get("route_names",""))
                    if not color or not str(color).startswith("#"):
                        # Asignar color consistente por nombre de ruta
                        if rname not in colores_usados:
                            paleta_rutas = ["#E74C3C","#3498DB","#2ECC71","#F39C12","#9B59B6","#1ABC9C","#E67E22","#34495E"]
                            colores_usados[rname] = paleta_rutas[len(colores_usados) % len(paleta_rutas)]
                        color = colores_usados[rname]

                    fig_red.add_trace(go.Scattermapbox(
                        lon=[c[0] for c in coords], lat=[c[1] for c in coords],
                        mode="lines", line=dict(width=2.5, color=color),
                        name=rname if rname else "Ruta",
                        legendgroup=rname, showlegend=rname not in [t.name for t in fig_red.data],
                        hovertemplate=f"🚌 {rname}<extra></extra>",
                    ))

            # Paradas
            if mostrar_paradas and gdf_stops_gtfs is not None and not gdf_stops_gtfs.empty:
                stops_show = gdf_stops_gtfs.copy()

                # Filtrar por rutas si hay selección (a través de los trips)
                if rutas_sel and "route_short_name" in df_od_gtfs.columns:
                    # obtener stop_ids de las rutas seleccionadas
                    trips_sel = feed_gtfs.get("trips", pd.DataFrame())
                    routes_sel_df = feed_gtfs.get("routes", pd.DataFrame())
                    if not trips_sel.empty and not routes_sel_df.empty and "route_short_name" in routes_sel_df.columns:
                        route_ids_sel = routes_sel_df[routes_sel_df["route_short_name"].isin(rutas_sel)]["route_id"].tolist()
                        trip_ids_sel  = trips_sel[trips_sel["route_id"].isin(route_ids_sel)]["trip_id"].tolist()
                        st_df = feed_gtfs.get("stop_times", pd.DataFrame())
                        if not st_df.empty:
                            stop_ids_sel = st_df[st_df["trip_id"].isin(trip_ids_sel)]["stop_id"].unique().tolist()
                            stops_show = stops_show[stops_show["stop_id"].isin(stop_ids_sel)]

                if solo_asignadas and "distrito_id" in stops_show.columns:
                    stops_show = stops_show[stops_show["distrito_id"].notna()]

                # Colorear paradas: verde si tiene distrito, gris si no
                if "distrito_id" in stops_show.columns:
                    color_stops = ["#22C55E" if pd.notna(d) else "#9CA3AF" for d in stops_show["distrito_id"]]
                else:
                    color_stops = "#3B82F6"

                hover_paradas = []
                for _, s in stops_show.iterrows():
                    nombre = s.get("stop_name", s.get("stop_id",""))
                    dist   = s.get("distrito_id","Sin asignar")
                    hover_paradas.append(f"🚏 {nombre}<br>Distrito: {dist}")

                fig_red.add_trace(go.Scattermapbox(
                    lon=stops_show["stop_lon"].tolist(),
                    lat=stops_show["stop_lat"].tolist(),
                    mode="markers",
                    marker=dict(size=6, color=color_stops, opacity=0.8),
                    text=hover_paradas, hoverinfo="text",
                    name="Paradas", showlegend=True,
                ))

            fig_red.update_layout(
                mapbox=dict(style="carto-positron", center=dict(lat=centro_lat, lon=centro_lon), zoom=9),
                height=580, margin=dict(l=0,r=0,t=0,b=0),
                legend=dict(orientation="v", x=0.01, y=0.99, bgcolor="rgba(255,255,255,0.8)"),
            )
            st.plotly_chart(fig_red, use_container_width=True, config={"scrollZoom": True})

            if mostrar_paradas and "distrito_id" in gdf_stops_gtfs.columns:
                n_asig  = gdf_stops_gtfs["distrito_id"].notna().sum()
                n_total = len(gdf_stops_gtfs)
                st.caption(f"🟢 Parada asignada a distrito MITMA ({n_asig}/{n_total}) · ⚪ Sin asignar")

        # Horarios de paso
        st.markdown("---")
        st.markdown("#### 🕐 Horarios")

        if feed_gtfs:
            _st_raw = feed_gtfs.get("stop_times", pd.DataFrame())
            _trips_raw = feed_gtfs.get("trips", pd.DataFrame())
            _stops_raw = feed_gtfs.get("stops", pd.DataFrame())
            _routes_raw = feed_gtfs.get("routes", pd.DataFrame())

            if not _st_raw.empty and not _trips_raw.empty:
                # Enriquecer trips con route_short_name y direction
                _cols_trip = ["trip_id", "route_id"]
                if "direction_id" in _trips_raw.columns:
                    _cols_trip.append("direction_id")
                if "trip_headsign" in _trips_raw.columns:
                    _cols_trip.append("trip_headsign")
                if "shape_id" in _trips_raw.columns:
                    _cols_trip.append("shape_id")
                if "trip_short_name" in _trips_raw.columns:
                    _cols_trip.append("trip_short_name")
                _trips_enrich = _trips_raw[_cols_trip].copy()
                if not _routes_raw.empty and "route_short_name" in _routes_raw.columns:
                    _trips_enrich = _trips_enrich.merge(_routes_raw[["route_id", "route_short_name"]], on="route_id", how="left")
                else:
                    _trips_enrich["route_short_name"] = _trips_enrich["route_id"]

                # Filtrar trips activos en el servicio seleccionado
                if od_trips_gtfs is not None and not od_trips_gtfs.empty and "trip_id" in od_trips_gtfs.columns:
                    _trip_ids_activos = set(od_trips_gtfs["trip_id"].tolist())
                    _trips_enrich = _trips_enrich[_trips_enrich["trip_id"].isin(_trip_ids_activos)]

                # Nombres de parada
                _stop_names = {}
                if not _stops_raw.empty and "stop_name" in _stops_raw.columns:
                    _stop_names = dict(zip(_stops_raw["stop_id"], _stops_raw["stop_name"]))

                _col_time = "departure_time" if "departure_time" in _st_raw.columns else "arrival_time"

                # ── Dos modos ─────────────────────────────────────────────
                _modo_hor = st.radio(
                    "Modo", ["📋 Por línea", "📍 Por parada"],
                    horizontal=True, key="radio_modo_horarios",
                )

                if _modo_hor == "📋 Por línea":
                    # ── MODO 1: Horario por línea (transpuesto) ───────────
                    _rutas_disp = sorted(_trips_enrich["route_short_name"].dropna().unique().tolist())
                    if _rutas_disp:
                        _linea_sel = st.selectbox("Línea", _rutas_disp, key="sel_hor_linea")

                        # Trips de esta línea (incluye sublíneas/variantes)
                        _tids_linea = _trips_enrich[_trips_enrich["route_short_name"] == _linea_sel]

                        # Sentido
                        _sentidos = {}
                        if "trip_headsign" in _tids_linea.columns:
                            _hs = _tids_linea["trip_headsign"].dropna().unique().tolist()
                            if len(_hs) > 1:
                                _sentidos = {h: _tids_linea[_tids_linea["trip_headsign"] == h]["trip_id"].tolist() for h in _hs}
                        if not _sentidos and "direction_id" in _tids_linea.columns:
                            for d_val in sorted(_tids_linea["direction_id"].dropna().unique()):
                                lbl = "Ida" if int(d_val) == 0 else "Vuelta"
                                _sentidos[lbl] = _tids_linea[_tids_linea["direction_id"] == d_val]["trip_id"].tolist()
                        if not _sentidos:
                            _sentidos = {"Todas": _tids_linea["trip_id"].tolist()}

                        _sent_sel = st.selectbox("Sentido", list(_sentidos.keys()), key="sel_hor_sentido")
                        _tids = _sentidos[_sent_sel]

                        _hor = _st_raw[_st_raw["trip_id"].isin(_tids)].copy()
                        _hor["stop_sequence"] = pd.to_numeric(_hor["stop_sequence"], errors="coerce")
                        _hor = _hor.dropna(subset=["stop_sequence"]).sort_values(["trip_id", "stop_sequence"])
                        _hor["Hora"] = _hor[_col_time].astype(str).str[:5]
                        _hor["Parada"] = _hor["stop_id"].map(_stop_names).fillna(_hor["stop_id"])
                        _hor["_seq"] = _hor["stop_sequence"].astype(int)

                        # ── Detectar variantes (código Optibus + nombre) ──
                        # Prioridad código: shape_id > trip_short_name > route_id
                        _var_col = None
                        _tids_linea_df = _tids_linea[_tids_linea["trip_id"].isin(_tids)]
                        for _vc in ["shape_id", "trip_short_name"]:
                            if _vc in _tids_linea_df.columns:
                                _vals = _tids_linea_df[_vc].dropna().unique()
                                if len(_vals) > 0:
                                    _var_col = _vc
                                    break
                        _tid_code = {}
                        if _var_col:
                            _tid_code = dict(zip(_tids_linea_df["trip_id"], _tids_linea_df[_var_col].fillna("—")))

                        # Primera → última parada de cada trip
                        _tid_nombre = {}
                        for tid in _tids:
                            _trip_st = _hor[_hor["trip_id"] == tid].sort_values("_seq")
                            if not _trip_st.empty:
                                _p1 = _trip_st.iloc[0]["Parada"]
                                _pN = _trip_st.iloc[-1]["Parada"]
                                _tid_nombre[tid] = f"{_p1} → {_pN}"

                        # Combinar: "código · nombre" si hay código, solo nombre si no
                        _variantes = {}
                        for tid in _tids:
                            _code = str(_tid_code.get(tid, ""))
                            _name = _tid_nombre.get(tid, "—")
                            _variantes[tid] = f"{_code} · {_name}" if _code and _code != "—" else _name

                        _var_opciones = sorted(set(_variantes.values()))
                        if len(_var_opciones) > 1:
                            _var_sel = st.multiselect(
                                "Variante (recorrido)", _var_opciones,
                                default=_var_opciones, key="ms_hor_variante",
                            )
                            _tids_filtrados = [t for t, v in _variantes.items() if v in _var_sel]
                            _hor = _hor[_hor["trip_id"].isin(_tids_filtrados)]
                        else:
                            _tids_filtrados = _tids

                        if _hor.empty:
                            st.info("Sin expediciones para la variante seleccionada.")
                        else:
                            # Orden de paradas: tomar el trip con más paradas como referencia
                            _ref_trip = _hor.groupby("trip_id")["_seq"].count().idxmax()
                            _orden = _hor[_hor["trip_id"] == _ref_trip].sort_values("_seq")[["stop_id", "Parada", "_seq"]]
                            _parada_label = {sid: p for sid, p in zip(_orden["stop_id"], _orden["Parada"])}

                            # Etiquetar trips por hora de salida
                            _primer = _hor.groupby("trip_id")[_col_time].min().sort_values()
                            _trip_labels = {tid: _hor[_hor["trip_id"] == tid][_col_time].min()[:5] for tid in _primer.index}

                            # Construir tabla transpuesta: filas=expediciones, columnas=paradas
                            _filas = []
                            for tid in _primer.index:
                                _fila = {"Salida": _trip_labels[tid]}
                                if len(_var_opciones) > 1:
                                    _fila["Variante"] = _variantes.get(tid, "—")
                                _trip_data = _hor[_hor["trip_id"] == tid]
                                for _, row in _trip_data.iterrows():
                                    col_name = _parada_label.get(row["stop_id"], row["Parada"])
                                    _fila[col_name] = row["Hora"]
                                _filas.append(_fila)

                            _df_hor = pd.DataFrame(_filas)
                            # Reordenar columnas: Salida + [Variante] + paradas en orden de recorrido
                            _cols_pre = ["Salida"]
                            if "Variante" in _df_hor.columns:
                                _cols_pre.append("Variante")
                            _cols_ord = _cols_pre + [_parada_label[sid] for sid in _orden["stop_id"] if _parada_label[sid] in _df_hor.columns]
                            _df_hor = _df_hor[[c for c in _cols_ord if c in _df_hor.columns]]

                            st.caption(f"Línea **{_linea_sel}** · sentido *{_sent_sel}* · {len(_tids_filtrados)} expediciones · {len(_orden)} paradas")
                            st.dataframe(_df_hor, use_container_width=True, hide_index=True,
                                         height=min(600, 35 * len(_df_hor) + 40))
                    else:
                        st.info("No hay rutas disponibles.")

                else:
                    # ── MODO 2: Todas las líneas que pasan por una parada ──
                    st.caption("Selecciona una parada para ver todas las expediciones de todas las líneas que pasan por ella.")

                    # Lista de paradas con al menos un trip activo
                    _stops_activos = _st_raw[_st_raw["trip_id"].isin(_trips_enrich["trip_id"])]["stop_id"].unique()
                    _opciones_parada = sorted(
                        [f"{_stop_names.get(s, s)} ({s})" for s in _stops_activos if s in _stop_names],
                    )
                    if _opciones_parada:
                        _par_sel_txt = st.selectbox("Parada", _opciones_parada, key="sel_hor_parada")
                        _par_id = _par_sel_txt.split("(")[-1].rstrip(")")

                        # Trips que pasan por esta parada
                        _trips_parada = _st_raw[_st_raw["stop_id"] == _par_id]["trip_id"].unique()
                        _trips_parada = [t for t in _trips_parada if t in set(_trips_enrich["trip_id"])]

                        if _trips_parada:
                            _hor_p = _st_raw[(_st_raw["trip_id"].isin(_trips_parada)) & (_st_raw["stop_id"] == _par_id)].copy()
                            _hor_p["Hora"] = _hor_p[_col_time].astype(str).str[:5]
                            _hor_p = _hor_p.merge(_trips_enrich[["trip_id", "route_short_name"]], on="trip_id", how="left")

                            # Sentido: primera y última parada del trip
                            _destinos = {}
                            for tid in _trips_parada:
                                _trip_st = _st_raw[_st_raw["trip_id"] == tid].copy()
                                _trip_st["stop_sequence"] = pd.to_numeric(_trip_st["stop_sequence"], errors="coerce")
                                _trip_st = _trip_st.dropna(subset=["stop_sequence"]).sort_values("stop_sequence")
                                if not _trip_st.empty:
                                    _last_stop = _trip_st.iloc[-1]["stop_id"]
                                    _destinos[tid] = _stop_names.get(_last_stop, _last_stop)

                            _hor_p["Destino"] = _hor_p["trip_id"].map(_destinos).fillna("—")
                            _tabla_p = (
                                _hor_p[["route_short_name", "Hora", "Destino"]]
                                .rename(columns={"route_short_name": "Línea"})
                                .sort_values("Hora")
                                .reset_index(drop=True)
                            )
                            st.caption(f"Parada **{_stop_names.get(_par_id, _par_id)}** · {len(_tabla_p)} expediciones")
                            st.dataframe(_tabla_p, use_container_width=True, hide_index=True,
                                         height=min(600, 35 * len(_tabla_p) + 40))
                        else:
                            st.info("Sin expediciones activas en esta parada para el servicio seleccionado.")
                    else:
                        st.info("No hay paradas con servicio activo.")
            else:
                st.info("El feed no tiene datos de stop_times.")
        else:
            st.info("Sube un GTFS para ver horarios.")


# ═════════════════════════════════════════════════════════════════════════════
# TAB BRECHAS
# ═════════════════════════════════════════════════════════════════════════════
if gtfs_activo and tab_brechas is not None:
    with tab_brechas:

        od_mitma_d = df_od_distritos if modo_distritos and df_od_distritos is not None else None

        if od_mitma_d is None or od_mitma_d.empty:
            st.info("Necesitas datos de distritos. Selecciona un municipio en modo 'Municipio (distritos)'.")
        else:
            def _normalizar_id(id_val):
                return str(id_val).replace("_AM", "").strip()

            def _es_distrito_real(id_val):
                clean = _normalizar_id(id_val)
                return clean.isdigit() and len(clean) == 7

            od_mitma_clean = od_mitma_d[
                od_mitma_d["id_origin"].apply(_es_distrito_real) &
                od_mitma_d["id_destination"].apply(_es_distrito_real)
            ].copy()
            if od_mitma_clean.empty:
                od_mitma_clean = od_mitma_d

            df_od_gtfs_clean = df_od_gtfs.copy()
            df_od_gtfs_clean["id_origin"]      = df_od_gtfs_clean["id_origin"].apply(_normalizar_id)
            df_od_gtfs_clean["id_destination"] = df_od_gtfs_clean["id_destination"].apply(_normalizar_id)

            nd_map = {}
            if gdf_mun_distritos is not None and "name" in gdf_mun_distritos.columns:
                nd_map = gdf_mun_distritos.set_index("id")["name"].to_dict()

            def _nd(id_val):
                return nd_map.get(id_val, nd_map.get(_normalizar_id(id_val), id_val))

            # ── Configuración compacta (expander horizontal) ─────────────
            with st.expander("⚙️ Configuración de brechas", expanded=False):
                _cfg1, _cfg2, _cfg3, _cfg4 = st.columns(4)
                with _cfg1:
                    nivel_brecha = st.radio(
                        "Nivel MITMA", ["Municipio completo", "Distrito (exacto)"],
                        index=0, key="radio_nivel_brecha", horizontal=True,
                        help="Municipio: suma todos los distritos.",
                    )
                with _cfg2:
                    sumar_ambos = st.toggle("Sumar ambos sentidos", value=False, key="tog_ambos_sentido")
                    solo_con_exp = st.toggle("Solo con expediciones GTFS", value=False, key="tog_solo_exp")
                with _cfg3:
                    _trips_src = od_trips_gtfs if od_trips_gtfs is not None and not od_trips_gtfs.empty else pd.DataFrame()
                    rutas_filtro = []
                    if not _trips_src.empty and "route_short_name" in _trips_src.columns:
                        rutas_disponibles_b = sorted(_trips_src["route_short_name"].dropna().unique().tolist())
                        rutas_filtro = st.multiselect(
                            "Línea GTFS", options=rutas_disponibles_b,
                            default=[], key="ms_rutas_brechas", placeholder="Todas…",
                        )
                with _cfg4:
                    n_opciones = st.slider("Flows a mostrar", 10, 100, 30, 10, key="sl_n_brechas")

                usar_muns_libres = st.toggle(
                    "Definir origen/destino manualmente",
                    value=False, key="chk_muns_libres_brecha",
                )
                codigos_orig_libres = None
                codigos_dest_libres = None
                if usar_muns_libres and gdf_mun_distritos is not None:
                    municipios_disponibles = sorted(gdf_mun_distritos["id_municipio"].unique().tolist())
                    nombres_mun_disp = dict(sorted({
                        gdf_zones[gdf_zones["id_base"] == m]["name"].values[0]
                        if len(gdf_zones[gdf_zones["id_base"] == m]) > 0 else m: m
                        for m in municipios_disponibles
                    }.items()))
                    _co1, _co2 = st.columns(2)
                    with _co1:
                        muns_orig_sel = st.multiselect("Origen", list(nombres_mun_disp.keys()),
                            default=list(nombres_mun_disp.keys())[:1], key="ms_muns_orig_brecha")
                    with _co2:
                        muns_dest_sel = st.multiselect("Destino", list(nombres_mun_disp.keys()),
                            default=list(nombres_mun_disp.keys())[1:2] if len(nombres_mun_disp)>1 else list(nombres_mun_disp.keys())[:1],
                            key="ms_muns_dest_brecha")
                    codigos_orig_libres = [nombres_mun_disp[n] for n in muns_orig_sel]
                    codigos_dest_libres = [nombres_mun_disp[n] for n in muns_dest_sel]

            # ── Calcular demanda y oferta ─────────────────────────────────────
            od_mitma_base = od_mitma_clean.copy()
            if usar_muns_libres and codigos_orig_libres and codigos_dest_libres:
                od_mitma_base = od_mitma_base[
                    od_mitma_base["id_origin"].str[:5].isin(codigos_orig_libres) &
                    od_mitma_base["id_destination"].str[:5].isin(codigos_dest_libres)
                ]
                od_mitma_base["_orig_key"] = od_mitma_base["id_origin"].str[:5]
                od_mitma_base["_dest_key"] = od_mitma_base["id_destination"].str[:5]
            elif nivel_brecha == "Municipio completo":
                od_mitma_base["_orig_key"] = od_mitma_base["id_origin"].str[:5]
                od_mitma_base["_dest_key"] = od_mitma_base["id_destination"].str[:5]
            else:
                od_mitma_base["_orig_key"] = od_mitma_base["id_origin"]
                od_mitma_base["_dest_key"] = od_mitma_base["id_destination"]

            demanda_agg = (
                od_mitma_base.groupby(["_orig_key", "_dest_key"])["n_trips"]
                .sum().reset_index()
                .rename(columns={"_orig_key": "id_origin", "_dest_key": "id_destination", "n_trips": "demanda_total"})
                .sort_values("demanda_total", ascending=False)
            )

            if nivel_brecha == "Municipio completo" or (usar_muns_libres and codigos_orig_libres):
                # Oferta PASS-THROUGH: cuenta una expedición por cada par (o→d) por el que
                # PASA el trip, aunque no sean inicio/fin de la línea. Usa la secuencia de
                # municipios cacheada (_trip_mun_seq_cached) — misma lógica que el curvograma.
                _seq_cache = _trip_mun_seq_cached if "_trip_mun_seq_cached" in dir() else {}
                if _seq_cache:
                    from collections import Counter as _Counter
                    # Filtrar a trips activos en el servicio seleccionado
                    _trips_activos = set(_trips_src["trip_id"].tolist()) if not _trips_src.empty else set()
                    _seq_filtrado = {k: v for k, v in _seq_cache.items() if k in _trips_activos} if _trips_activos else _seq_cache
                    _cnt_of = _Counter()
                    for _seq in _seq_filtrado.values():
                        # Deduplicar a primera aparición (misma lógica que curvograma seq.index)
                        _seen = []
                        _seen_set = set()
                        for _m in _seq:
                            if _m not in _seen_set:
                                _seen_set.add(_m)
                                _seen.append(_m)
                        _n = len(_seen)
                        for _i in range(_n):
                            for _j in range(_i + 1, _n):
                                _cnt_of[(_seen[_i], _seen[_j])] += 1
                    oferta_agg = (
                        pd.DataFrame([{"id_origin": o, "id_destination": d, "oferta_total": c}
                                      for (o, d), c in _cnt_of.items()])
                        if _cnt_of else pd.DataFrame(columns=["id_origin", "id_destination", "oferta_total"])
                    )
                else:
                    df_od_gtfs_agg = df_od_gtfs_clean.copy()
                    df_od_gtfs_agg["_orig_key"] = df_od_gtfs_agg["id_origin"].str[:5]
                    df_od_gtfs_agg["_dest_key"] = df_od_gtfs_agg["id_destination"].str[:5]
                    oferta_agg = (
                        df_od_gtfs_agg.groupby(["_orig_key", "_dest_key"])["n_expediciones"]
                        .sum().reset_index()
                        .rename(columns={"_orig_key": "id_origin", "_dest_key": "id_destination", "n_expediciones": "oferta_total"})
                    ) if not df_od_gtfs_agg.empty else pd.DataFrame(columns=["id_origin","id_destination","oferta_total"])
                if not od_trips_gtfs.empty:
                    od_trips_para_curva = od_trips_gtfs.copy()
                    od_trips_para_curva["id_origin"]      = od_trips_para_curva["id_origin"].apply(_normalizar_id).str[:5]
                    od_trips_para_curva["id_destination"] = od_trips_para_curva["id_destination"].apply(_normalizar_id).str[:5]
                else:
                    od_trips_para_curva = pd.DataFrame()
                def _nd_nivel(id_val):
                    nombre = gdf_zones[gdf_zones["id_base"] == id_val]["name"].values
                    return nombre[0] if len(nombre) > 0 else id_val
            else:
                oferta_agg = (
                    df_od_gtfs_clean.groupby(["id_origin", "id_destination"])["n_expediciones"]
                    .sum().reset_index()
                    .rename(columns={"n_expediciones": "oferta_total"})
                ) if not df_od_gtfs_clean.empty else pd.DataFrame(columns=["id_origin","id_destination","oferta_total"])
                od_trips_para_curva = pd.DataFrame()
                _nd_nivel = _nd

            tabla_brechas = demanda_agg.merge(oferta_agg, on=["id_origin","id_destination"], how="left")
            tabla_brechas["oferta_total"] = tabla_brechas["oferta_total"].fillna(0)
            tabla_brechas["ratio"]        = (tabla_brechas["demanda_total"] / tabla_brechas["oferta_total"].replace(0, float("nan"))).round(1)
            tabla_brechas["viaj_x_exp"]   = tabla_brechas["ratio"].apply(lambda x: round(x) if pd.notna(x) and x != float("nan") else None)
            tabla_brechas["Origen"]       = tabla_brechas["id_origin"].apply(_nd_nivel)
            tabla_brechas["Destino"]      = tabla_brechas["id_destination"].apply(_nd_nivel)

            _es_mun_nivel = nivel_brecha == "Municipio completo" or (usar_muns_libres and codigos_orig_libres)
            if (_es_mun_nivel and _seq_cache and not _trips_src.empty
                    and "route_short_name" in _trips_src.columns):
                # Líneas por par PASS-THROUGH: una línea cuenta para (o→d) si algún trip suyo
                # pasa por ambos municipios (en ese orden), aunque no sean inicio/fin.
                _trip_route = dict(zip(_trips_src["trip_id"], _trips_src["route_short_name"]))
                _pares_rutas = {}
                _trips_activos_l = set(_trips_src["trip_id"].tolist()) if not _trips_src.empty else set()
                _seq_filtrado_l = {k: v for k, v in _seq_cache.items() if k in _trips_activos_l} if _trips_activos_l else _seq_cache
                for _tid, _seq in _seq_filtrado_l.items():
                    _rt = _trip_route.get(_tid)
                    if _rt is None or (isinstance(_rt, float) and pd.isna(_rt)):
                        continue
                    # Deduplicar a primera aparición
                    _seen = []
                    _seen_set = set()
                    for _m in _seq:
                        if _m not in _seen_set:
                            _seen_set.add(_m)
                            _seen.append(_m)
                    _n = len(_seen)
                    for _i in range(_n):
                        for _j in range(_i + 1, _n):
                            _pares_rutas.setdefault((_seen[_i], _seen[_j]), set()).add(str(_rt))
                lineas_por_par = (
                    pd.DataFrame([{"id_origin": o, "id_destination": d,
                                   "lineas_gtfs": ", ".join(sorted(rs))}
                                  for (o, d), rs in _pares_rutas.items()])
                    if _pares_rutas else pd.DataFrame(columns=["id_origin", "id_destination", "lineas_gtfs"])
                )
                if not lineas_por_par.empty:
                    tabla_brechas = tabla_brechas.merge(lineas_por_par, on=["id_origin", "id_destination"], how="left")
                    tabla_brechas["lineas_gtfs"] = tabla_brechas["lineas_gtfs"].fillna("—")
                else:
                    tabla_brechas["lineas_gtfs"] = "—"
            elif not _trips_src.empty and "route_short_name" in _trips_src.columns:
                _trips_n = _trips_src.copy()
                _trips_n["id_origin"]      = _trips_n["id_origin"].apply(_normalizar_id)
                _trips_n["id_destination"] = _trips_n["id_destination"].apply(_normalizar_id)
                if nivel_brecha == "Municipio completo" or (usar_muns_libres and codigos_orig_libres):
                    _trips_n["id_origin"]      = _trips_n["id_origin"].str[:5]
                    _trips_n["id_destination"] = _trips_n["id_destination"].str[:5]
                lineas_por_par = (
                    _trips_n.dropna(subset=["route_short_name"])
                    .groupby(["id_origin", "id_destination"])["route_short_name"]
                    .apply(lambda s: ", ".join(sorted(s.unique())))
                    .reset_index().rename(columns={"route_short_name": "lineas_gtfs"})
                )
                tabla_brechas = tabla_brechas.merge(lineas_por_par, on=["id_origin","id_destination"], how="left")
                tabla_brechas["lineas_gtfs"] = tabla_brechas["lineas_gtfs"].fillna("—")
            else:
                tabla_brechas["lineas_gtfs"] = "—"

            # ── Filtros y selector ────────────────────────────────────────────
            tabla_filtrada = tabla_brechas[tabla_brechas["oferta_total"] > 0] if solo_con_exp else tabla_brechas

            if rutas_filtro:
                _trips_ruta = _trips_src[_trips_src["route_short_name"].isin(rutas_filtro)].copy()
                _trips_ruta["id_origin"]      = _trips_ruta["id_origin"].apply(_normalizar_id)
                _trips_ruta["id_destination"] = _trips_ruta["id_destination"].apply(_normalizar_id)
                if nivel_brecha == "Municipio completo" or (usar_muns_libres and codigos_orig_libres):
                    _trips_ruta["id_origin"]      = _trips_ruta["id_origin"].str[:5]
                    _trips_ruta["id_destination"] = _trips_ruta["id_destination"].str[:5]
                pares_con_ruta = set(zip(_trips_ruta["id_origin"], _trips_ruta["id_destination"]))
                tabla_filtrada = tabla_filtrada[tabla_filtrada.apply(
                    lambda r: (r["id_origin"], r["id_destination"]) in pares_con_ruta, axis=1
                )]

            top_flows = tabla_filtrada.head(n_opciones)
            opciones_brechas = {}
            for _, row in top_flows.iterrows():
                icon      = "✅" if row["oferta_total"] > 0 else "⬜"
                ratio_txt = f"{row['ratio']:.0f}x" if pd.notna(row["ratio"]) else "sin oferta"
                lbl = f"{icon} {row['Origen']} → {row['Destino']} ({ratio_txt})"
                opciones_brechas[lbl] = (row["id_origin"], row["id_destination"])

            # ── Selecciona corredor(es) ────────────────────────────────
            st.markdown("**Selecciona corredor(es)**")
            pares_sel = st.multiselect(
                "", options=list(opciones_brechas.keys()),
                default=[list(opciones_brechas.keys())[0]] if opciones_brechas else [],
                max_selections=4, key="ms_brechas_flows", label_visibility="collapsed",
            )


            # ── Contenido principal (ancho completo) ──────────────────────
            if not pares_sel:
                st.info("👈 Selecciona al menos un corredor.")
            else:
                # Preparar od_trips
                _trips_curva = od_trips_gtfs if od_trips_gtfs is not None and not od_trips_gtfs.empty else pd.DataFrame()
                if not _trips_curva.empty:
                    od_trips_norm = _trips_curva.copy()
                    od_trips_norm["id_origin"]      = od_trips_norm["id_origin"].apply(_normalizar_id)
                    od_trips_norm["id_destination"] = od_trips_norm["id_destination"].apply(_normalizar_id)
                else:
                    od_trips_norm = pd.DataFrame()
                if "od_trips_para_curva" in dir() and not od_trips_para_curva.empty:
                    od_trips_norm = od_trips_para_curva

                # ── MAPA ARRIBA (ancho completo dentro de col_main) ───────
                import json as _json2
                import re as _re_ch

                _paleta_muns  = ["#1F77B4","#FF7F0E","#2CA02C","#D62728","#9467BD","#8C564B","#E377C2","#17BECF"]
                _paleta_rutas = ["#E74C3C","#3498DB","#27AE60","#F39C12","#8E44AD","#16A085","#E67E22","#2C3E50"]
                _muns_unicos  = sorted(gdf_mun_distritos["id_municipio"].unique().tolist()) if gdf_mun_distritos is not None else []
                _color_mun    = {m: _paleta_muns[i % len(_paleta_muns)] for i,m in enumerate(_muns_unicos)}

                fig_ch = go.Figure()
                if gdf_mun_distritos is not None and not gdf_mun_distritos.empty:
                    for mun_id in _muns_unicos:
                        sub  = gdf_mun_distritos[gdf_mun_distritos["id_municipio"] == mun_id]
                        gsub = _json2.loads(sub.to_json())
                        mun_n = gdf_zones[gdf_zones["id_base"]==mun_id]["name"].values
                        fig_ch.add_trace(go.Choroplethmapbox(
                            geojson=gsub, locations=sub.index, z=[1]*len(sub),
                            colorscale=[[0,"rgba(255,255,255,0.03)"],[1,"rgba(255,255,255,0.03)"]],
                            showscale=False,
                            marker=dict(line=dict(width=2, color=_color_mun[mun_id])),
                            text=sub["name"] if "name" in sub.columns else sub["id"],
                            hoverinfo="text",
                            name=mun_n[0] if len(mun_n)>0 else mun_id,
                            showlegend=True, legendgroup=mun_id,
                        ))

                _cr = {}
                if gdf_shapes_gtfs is not None and not gdf_shapes_gtfs.empty:
                    _lr = set()
                    for _, sh in gdf_shapes_gtfs.iterrows():
                        rname = sh.get("route_names","") or ""
                        if rname not in _cr:
                            _cr[rname] = _paleta_rutas[len(_cr) % len(_paleta_rutas)]
                        csh = sh.get("route_color") or _cr[rname]
                        if not str(csh).startswith("#"): csh = _cr[rname]
                        coords = list(sh["geometry"].coords)
                        fig_ch.add_trace(go.Scattermapbox(
                            lon=[c[0] for c in coords], lat=[c[1] for c in coords],
                            mode="lines", line=dict(width=2.5, color=csh),
                            name=rname, legendgroup="r_"+rname,
                            showlegend=rname not in _lr,
                            hovertemplate=f"🚌 {rname}<extra></extra>",
                        ))
                        _lr.add(rname)

                if gdf_stops_gtfs is not None and not gdf_stops_gtfs.empty and feed_gtfs is not None:
                    _st_ch = feed_gtfs.get("stop_times", pd.DataFrame())
                    _tr_ch = feed_gtfs.get("trips",      pd.DataFrame())
                    _ro_ch = feed_gtfs.get("routes",     pd.DataFrame())
                    _sp_ch = feed_gtfs.get("stops",      pd.DataFrame())
                    if not _st_ch.empty and not _tr_ch.empty and not _sp_ch.empty:
                        _st_ch["stop_sequence"] = pd.to_numeric(_st_ch["stop_sequence"], errors="coerce")
                        _st_s = _st_ch.sort_values(["trip_id","stop_sequence"])
                        _trip_r = (_tr_ch.merge(
                            _ro_ch[["route_id","route_short_name"]] if not _ro_ch.empty and "route_short_name" in _ro_ch.columns
                            else _tr_ch[["route_id"]].assign(route_short_name=""),
                            on="route_id", how="left").drop_duplicates("route_id"))
                        _sp_ch["stop_lat"] = pd.to_numeric(_sp_ch["stop_lat"], errors="coerce")
                        _sp_ch["stop_lon"] = pd.to_numeric(_sp_ch["stop_lon"], errors="coerce")
                        _smap = _sp_ch.set_index("stop_id")[["stop_lat","stop_lon"] + (["stop_name"] if "stop_name" in _sp_ch.columns else [])].to_dict("index")
                        # Asegurar colores para rutas sin shapes
                        for _rn in _trip_r["route_short_name"].dropna().unique():
                            if _rn and _rn not in _cr:
                                _cr[_rn] = _paleta_rutas[len(_cr) % len(_paleta_rutas)]
                        for _, tr in _trip_r.iterrows():
                            tid = tr["trip_id"]; rname = tr.get("route_short_name","") or ""
                            ts  = _st_s[_st_s["trip_id"]==tid]
                            if ts.empty: continue
                            for sid, etiq, sym in [(ts.iloc[0]["stop_id"],"▲","triangle-up"),(ts.iloc[-1]["stop_id"],"■","square")]:
                                if sid not in _smap: continue
                                s = _smap[sid]
                                fig_ch.add_trace(go.Scattermapbox(
                                    lon=[s["stop_lon"]], lat=[s["stop_lat"]],
                                    mode="markers+text",
                                    marker=dict(size=11, color=_cr.get(rname,"#333"), symbol=sym),
                                    text=[s.get("stop_name", sid)],
                                    textposition="top right", textfont=dict(size=9),
                                    hovertemplate=f"{etiq} {rname}: {s.get('stop_name',sid)}<extra></extra>",
                                    showlegend=False,
                                ))

                if gdf_mun_distritos is not None and not gdf_mun_distritos.empty:
                    def _etiq_d(name):
                        m = _re_ch.search(r"distrito\s*(\d+)", str(name), _re_ch.IGNORECASE)
                        return f"D{m.group(1).zfill(2)}" if m else str(name)[:5]
                    fig_ch.add_trace(go.Scattermapbox(
                        lon=gdf_mun_distritos["lon"].tolist(),
                        lat=gdf_mun_distritos["lat"].tolist(),
                        mode="text",
                        text=gdf_mun_distritos["name"].apply(_etiq_d) if "name" in gdf_mun_distritos.columns else gdf_mun_distritos["id"],
                        textfont=dict(size=9, color="#111"),
                        hoverinfo="skip", showlegend=False,
                    ))

                clat = gdf_mun_distritos["lat"].mean() if gdf_mun_distritos is not None else 40.4
                clon = gdf_mun_distritos["lon"].mean() if gdf_mun_distritos is not None else -3.7
                fig_ch.update_layout(
                    mapbox=dict(style="carto-positron", center=dict(lat=clat, lon=clon), zoom=9),
                    height=380, margin=dict(l=0, r=0, t=0, b=0),
                    legend=dict(orientation="v", x=0.01, y=0.99,
                                bgcolor="rgba(255,255,255,0.85)", font=dict(size=10)),
                )
                # Mapa | Tabla ODs lado a lado
                _col_mapa, _col_tabla = st.columns([3, 1])
                with _col_mapa:
                    st.plotly_chart(fig_ch, use_container_width=True,
                                    key="mapa_red_brechas", config={"scrollZoom": True})
                    st.caption("▲ parada inicial · ■ parada final · Borde = municipio · Línea = ruta GTFS")
                with _col_tabla:
                    st.markdown("**Top corredores**")
                    cols_t2 = ["Origen","Destino","demanda_total","oferta_total","ratio","lineas_gtfs"]
                    cols_t2 = [c for c in cols_t2 if c in top_flows.columns]
                    st.dataframe(
                        top_flows[cols_t2].rename(columns={
                            "demanda_total": "Viajes", "oferta_total": "Exp.",
                            "ratio": "Ratio", "lineas_gtfs": "Líneas",
                        }),
                        use_container_width=True, hide_index=True, height=360,
                    )

                st.divider()

                # ── NUEVO: Resumen oferta por LÍNEA (todas las variantes) ─────
                st.markdown("#### 🚌 Oferta por línea GTFS")
                st.caption(
                    "Agrupa **todas** las variantes de una misma ruta "
                    "(distintos recorridos, paradas inicio/fin) para mostrar "
                    "la oferta total de la línea frente a la demanda del corredor que cubre."
                )

                if not _trips_src.empty and "route_short_name" in _trips_src.columns:
                    _trips_linea = _trips_src.copy()
                    _trips_linea["id_origin"]      = _trips_linea["id_origin"].apply(_normalizar_id)
                    _trips_linea["id_destination"] = _trips_linea["id_destination"].apply(_normalizar_id)

                    _es_nivel_mun = nivel_brecha == "Municipio completo" or (usar_muns_libres and codigos_orig_libres)
                    if _es_nivel_mun:
                        _trips_linea["_orig"] = _trips_linea["id_origin"].str[:5]
                        _trips_linea["_dest"] = _trips_linea["id_destination"].str[:5]
                    else:
                        _trips_linea["_orig"] = _trips_linea["id_origin"]
                        _trips_linea["_dest"] = _trips_linea["id_destination"]

                    # ── Construir mapa trip → secuencia de municipios ────────
                    # Usar datos pre-calculados en cache (OPT v2.3)
                    _mapa_stop_mun = _mapa_stop_mun_cached if "_mapa_stop_mun_cached" in dir() else {}
                    _trip_municipios_base = _trip_mun_seq_cached if "_trip_mun_seq_cached" in dir() else {}

                    # Si el nivel es distrito (no municipio), recalcular a nivel distrito
                    if _es_nivel_mun:
                        _trip_municipios = _trip_municipios_base
                    else:
                        # A nivel distrito, necesitamos la secuencia de distritos (no municipios)
                        _trip_municipios = {}
                        _st_feed = feed_gtfs.get("stop_times", pd.DataFrame()) if feed_gtfs else pd.DataFrame()
                        _mapa_stop_dist = {}
                        if gdf_stops_gtfs is not None and "stop_id" in gdf_stops_gtfs.columns and "distrito_id" in gdf_stops_gtfs.columns:
                            for _, _s in gdf_stops_gtfs[["stop_id", "distrito_id"]].dropna().drop_duplicates("stop_id").iterrows():
                                _mapa_stop_dist[_s["stop_id"]] = _normalizar_id(str(_s["distrito_id"]))
                        if not _st_feed.empty and _mapa_stop_dist:
                            _st_seq = _st_feed.copy()
                            _st_seq["stop_sequence"] = pd.to_numeric(_st_seq["stop_sequence"], errors="coerce")
                            _st_seq = _st_seq.dropna(subset=["stop_sequence"]).sort_values(["trip_id", "stop_sequence"])
                            _st_seq["_dist"] = _st_seq["stop_id"].map(_mapa_stop_dist)
                            for tid, grp in _st_seq.dropna(subset=["_dist"]).groupby("trip_id"):
                                seq = []
                                for d in grp["_dist"].tolist():
                                    if not seq or seq[-1] != d:
                                        seq.append(d)
                                _trip_municipios[tid] = seq

                    # ── Tabla resumen por línea ──────────────────────────────
                    resumen_lineas = []
                    _linea_muns = {}  # ruta → set de municipios que toca

                    for ruta_nombre, grp_ruta in _trips_linea.groupby("route_short_name"):
                        n_exp = grp_ruta["trip_id"].nunique()
                        pares_od = set(zip(grp_ruta["_orig"], grp_ruta["_dest"]))
                        pares_no_dir = set(tuple(sorted([o, d])) for o, d in pares_od)

                        # Municipios por los que PASA la ruta (de los trips intermedios)
                        todos_muns_ruta = set()
                        for tid in grp_ruta["trip_id"].unique():
                            if tid in _trip_municipios:
                                todos_muns_ruta.update(_trip_municipios[tid])
                        if not todos_muns_ruta:
                            todos_muns_ruta = set(grp_ruta["_orig"].tolist() + grp_ruta["_dest"].tolist())
                        _linea_muns[ruta_nombre] = sorted(todos_muns_ruta)

                        demanda_ruta = 0
                        for o, d in pares_od:
                            mask_dem = (demanda_agg["id_origin"] == o) & (demanda_agg["id_destination"] == d)
                            demanda_ruta += demanda_agg.loc[mask_dem, "demanda_total"].sum()

                        nombres_mun_ruta = [_nd_nivel(m) for m in sorted(todos_muns_ruta)]
                        resumen_lineas.append({
                            "Línea":         ruta_nombre,
                            "Exp. totales":  n_exp,
                            "Exp. /sentido": round(n_exp / max(len(pares_no_dir), 1) / 2) if pares_no_dir else n_exp,
                            "Pares OD":      len(pares_od),
                            "Corredor":      " ↔ ".join(nombres_mun_ruta[:5]) + ("…" if len(nombres_mun_ruta) > 5 else ""),
                            "Viajes telefonía": int(demanda_ruta),
                            "Ratio vj/exp":  round(demanda_ruta / max(n_exp, 1), 1),
                        })

                    df_resumen_lineas = pd.DataFrame(resumen_lineas).sort_values("Exp. totales", ascending=False)
                    if not df_resumen_lineas.empty:
                        st.dataframe(
                            df_resumen_lineas, use_container_width=True, hide_index=True,
                            column_config={
                                "Viajes telefonía": st.column_config.NumberColumn(format="%d"),
                                "Ratio vj/exp":  st.column_config.NumberColumn(format="%.1f"),
                            },
                        )

                    # ── Curvograma por tramo: selección libre de línea + par OD ──
                    st.markdown("---")
                    st.markdown("##### 📊 Curvograma por tramo de línea")
                    st.caption(
                        "Selecciona una línea y un par de municipios. "
                        "Se cuentan **todas** las expediciones que pasan por ambos municipios "
                        "(aunque el trip empiece o termine en otro sitio)."
                    )

                    _lineas_disp = df_resumen_lineas["Línea"].tolist() if not df_resumen_lineas.empty else []

                    lineas_curvo = st.multiselect(
                        "Líneas (puedes superponer varias)", options=_lineas_disp,
                        default=_lineas_disp[:1],
                        key="ms_lineas_curvo",
                    )

                    _ctgl1, _ctgl2 = st.columns(2)
                    with _ctgl1:
                        ocultar_madrugada = st.toggle(
                            "Ocultar madrugada (0h–5h)", value=False, key="tog_ocultar_madrugada"
                        )
                    with _ctgl2:
                        mostrar_alta_demanda = st.toggle(
                            "Marcar alta demanda sin servicio (🔴/🟡)", value=False,
                            key="tog_alta_demanda_curvo",
                        )

                    # ── Colores reales del GTFS por línea ─────────────────
                    _paleta_fallback = ["#F97316", "#8B5CF6", "#10B981", "#EF4444",
                                        "#0EA5E9", "#EAB308", "#EC4899", "#14B8A6"]
                    _routes_feed_c = feed_gtfs.get("routes", pd.DataFrame()) if feed_gtfs else pd.DataFrame()
                    _color_por_linea = {}
                    if not _routes_feed_c.empty and "route_short_name" in _routes_feed_c.columns:
                        for _, _r in _routes_feed_c.iterrows():
                            _nm = str(_r.get("route_short_name") or _r.get("route_id") or "")
                            _col = str(_r.get("route_color") or "").strip().lstrip("#")
                            if len(_col) == 6:
                                _color_por_linea[_nm] = "#" + _col

                    def _color_linea(nombre, idx):
                        c = _color_por_linea.get(str(nombre))
                        if c and c.lower() not in ("#ffffff", "#000000"):
                            return c
                        return _paleta_fallback[idx % len(_paleta_fallback)]

                    def _hex_rgba(hexcol, alpha):
                        h = hexcol.lstrip("#")
                        try:
                            r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
                            return f"rgba({r},{g},{b},{alpha})"
                        except Exception:
                            return hexcol

                    # Municipios = unión de los que tocan las líneas seleccionadas
                    _muns_de_lineas = set()
                    for _lc in lineas_curvo:
                        _muns_de_lineas.update(_linea_muns.get(_lc, []))
                    _muns_nombres_curvo = {_nd_nivel(m): m for m in sorted(_muns_de_lineas)}

                    col_o, col_d = st.columns(2)
                    with col_o:
                        orig_curvo_nombre = st.selectbox(
                            "Origen (pasa por)", options=list(_muns_nombres_curvo.keys()),
                            index=0 if _muns_nombres_curvo else None,
                            key="sb_orig_curvo",
                        )
                    with col_d:
                        dest_curvo_nombre = st.selectbox(
                            "Destino (pasa por)", options=list(_muns_nombres_curvo.keys()),
                            index=min(1, len(_muns_nombres_curvo)-1) if len(_muns_nombres_curvo) > 1 else 0,
                            key="sb_dest_curvo",
                        )

                    orig_curvo = _muns_nombres_curvo.get(orig_curvo_nombre)
                    dest_curvo = _muns_nombres_curvo.get(dest_curvo_nombre)

                    # ── Helpers ───────────────────────────────────────────
                    # Hora de paso por la PRIMERA parada de cada municipio para cada trip
                    # (en vez de la hora de cabecera). Corrige el desfase del curvograma.
                    _trip_mun_hora = {}
                    _st_h = feed_gtfs.get("stop_times", pd.DataFrame()) if feed_gtfs else pd.DataFrame()
                    _mapa_stop_nivel = {}
                    if gdf_stops_gtfs is not None and "stop_id" in gdf_stops_gtfs.columns and "distrito_id" in gdf_stops_gtfs.columns:
                        for _, _s in gdf_stops_gtfs[["stop_id", "distrito_id"]].dropna().drop_duplicates("stop_id").iterrows():
                            _full = _normalizar_id(str(_s["distrito_id"]))
                            _mapa_stop_nivel[_s["stop_id"]] = _full[:5] if _es_nivel_mun else _full
                    if not _st_h.empty and _mapa_stop_nivel:
                        _sth = _st_h.copy()
                        _sth["stop_sequence"] = pd.to_numeric(_sth["stop_sequence"], errors="coerce")
                        _sth = _sth.dropna(subset=["stop_sequence"]).sort_values(["trip_id", "stop_sequence"])
                        _col_time = "departure_time" if "departure_time" in _sth.columns else "arrival_time"
                        _sth["_mun"] = _sth["stop_id"].map(_mapa_stop_nivel)
                        _sth["_hora"] = pd.to_numeric(
                            _sth[_col_time].astype(str).str.slice(0, 2), errors="coerce"
                        )
                        for tid, grp in _sth.dropna(subset=["_mun"]).groupby("trip_id"):
                            d = {}
                            for _mn, _hr in zip(grp["_mun"].tolist(), grp["_hora"].tolist()):
                                if _mn not in d and pd.notna(_hr):   # primera parada del muni
                                    d[_mn] = int(_hr) % 24
                            _trip_mun_hora[tid] = d

                    def _exp_por_hora(trip_ids, origen_mun):
                        """Expediciones por hora según paso por la primera parada de origen_mun."""
                        horas = pd.Series(0, index=range(24))
                        for tid in trip_ids:
                            h = _trip_mun_hora.get(tid, {}).get(origen_mun)
                            if h is not None:
                                horas[h] += 1
                        return horas

                    def _trips_ida_vuelta(linea, o, d):
                        """Devuelve (trips_ida, trips_vuelta) de una línea para el par o→d."""
                        ids = set(_trips_linea[_trips_linea["route_short_name"] == linea]["trip_id"].tolist())
                        ida, vuelta = [], []
                        for tid in ids:
                            seq = _trip_municipios.get(tid, [])
                            if o in seq and d in seq:
                                io, idd = seq.index(o), seq.index(d)
                                if io < idd:
                                    ida.append(tid)
                                elif idd < io:
                                    vuelta.append(tid)
                        return ida, vuelta

                    # Demanda telefonía por hora para un sentido (o→d)
                    _od_mitma_tramo = pd.DataFrame()
                    if "df_od_dist_raw" in dir() and df_od_dist_raw is not None and not df_od_dist_raw.empty:
                        _od_mitma_tramo = df_od_dist_raw.copy()
                        if "hour" in _od_mitma_tramo.columns:
                            _od_mitma_tramo = _od_mitma_tramo[_od_mitma_tramo["hour"] >= 0]
                        _od_mitma_tramo = analisis.clasificar_tipo_dia(_od_mitma_tramo)
                        if tipo_dia != "Todos":
                            _od_mitma_tramo = analisis.filtrar_tipo_dia(_od_mitma_tramo, tipo_dia)

                    def _dem_por_hora(o, d):
                        """Viajes telefonía por hora (0-23) para el sentido o→d."""
                        if _od_mitma_tramo.empty:
                            return pd.Series(0, index=range(24))
                        _oc = _od_mitma_tramo["id_origin"].str[:5] if _es_nivel_mun else _od_mitma_tramo["id_origin"]
                        _dc = _od_mitma_tramo["id_destination"].str[:5] if _es_nivel_mun else _od_mitma_tramo["id_destination"]
                        m = (_oc == o) & (_dc == d) & (_od_mitma_tramo["hour"] >= 0)
                        return (
                            _od_mitma_tramo[m].groupby("hour")["n_trips"].sum()
                            .reindex(range(24), fill_value=0)
                        )

                    if orig_curvo and dest_curvo and orig_curvo != dest_curvo and lineas_curvo:
                        fig_tramo = go.Figure()
                        resumen_exp = []

                        # Precalcular expediciones por línea y sentido
                        # IDA: hora de paso por orig_curvo · VUELTA: hora de paso por dest_curvo
                        exp_por_linea = {}  # lc -> (exp_ida, exp_vuelta)
                        for lc in lineas_curvo:
                            t_ida, t_vuelta = _trips_ida_vuelta(lc, orig_curvo, dest_curvo)
                            exp_por_linea[lc] = (
                                _exp_por_hora(t_ida, orig_curvo),
                                _exp_por_hora(t_vuelta, dest_curvo),
                            )
                            resumen_exp.append(f"**{lc}**: {len(t_ida)} ida · {len(t_vuelta)} vuelta")

                        dem_ida    = _dem_por_hora(orig_curvo, dest_curvo)
                        dem_vuelta = _dem_por_hora(dest_curvo, orig_curvo)

                        titulo_tramo = f"{orig_curvo_nombre} ⇄ {dest_curvo_nombre}"
                        st.info(" · ".join(resumen_exp) + f"  —  {titulo_tramo}")

                        x_range = [5.5, 23.5] if ocultar_madrugada else [-0.5, 23.5]

                        def _fig_sentido(sentido, dem, titulo_dir):
                            """Construye una figura para un sentido: barras apiladas + línea telefonía delante."""
                            fig = go.Figure()
                            # Barras apiladas por línea (formato como el gráfico de abajo)
                            exp_total = pd.Series(0, index=range(24))
                            for i, lc in enumerate(lineas_curvo):
                                exp = exp_por_linea[lc][0 if sentido == "ida" else 1]
                                exp_total = exp_total.add(exp, fill_value=0)
                                base = _color_linea(lc, i)
                                fig.add_trace(go.Bar(
                                    x=list(range(24)), y=exp.values,
                                    name=f"{lc}",
                                    marker_color=_hex_rgba(base, 0.80),
                                    marker_line=dict(color=base, width=1),
                                    width=0.5,
                                    yaxis="y2",
                                    zorder=1,
                                ))
                            # Línea telefonía — zorder alto para quedar SIEMPRE delante
                            fig.add_trace(go.Scatter(
                                x=list(range(24)), y=dem.values,
                                name="Viajes telefonía", mode="lines+markers",
                                line=dict(color="#1D4ED8", width=3),
                                marker=dict(size=6, color="#1D4ED8", line=dict(color="white", width=1.5)),
                                yaxis="y1",
                                zorder=10,
                            ))

                            # Sombreado de alta demanda sin servicio (opcional)
                            if mostrar_alta_demanda:
                                mediana_d = dem.quantile(0.5)
                                p75_d     = dem.quantile(0.75)
                                for h in range(24):
                                    if exp_total.get(h, 0) == 0 and dem.get(h, 0) > mediana_d:
                                        fig.add_vrect(
                                            x0=h-0.5, x1=h+0.5,
                                            fillcolor="rgba(220,38,38,0.13)" if dem.get(h, 0) > p75_d
                                                      else "rgba(251,191,36,0.10)",
                                            line_width=0,
                                        )

                            fig.update_layout(
                                title=dict(text=titulo_dir, font=dict(size=15, color="#1E293B"),
                                           x=0, xanchor="left"),
                                barmode="stack",
                                bargap=0.2,
                                xaxis=dict(title="Hora del día", tickmode="linear", dtick=1, range=x_range),
                                yaxis=dict(
                                    title=dict(text="Viajes telefonía", font=dict(color="#1D4ED8")),
                                    tickfont=dict(color="#1D4ED8"),
                                    rangemode="tozero",
                                ),
                                yaxis2=dict(
                                    title=dict(text="Expediciones GTFS", font=dict(color="#666")),
                                    tickfont=dict(color="#666"),
                                    overlaying="y", side="right",
                                    dtick=1, tickformat="d", rangemode="tozero",
                                ),
                                legend=dict(orientation="h", y=1.16, x=0, font=dict(size=11)),
                                height=360, template="plotly_white",
                                margin=dict(l=0, r=0, t=70, b=0),
                            )
                            return fig

                        # Dos gráficas separadas: ida y vuelta
                        fig_ida = _fig_sentido(
                            "ida", dem_ida,
                            f"IDA · {orig_curvo_nombre} → {dest_curvo_nombre}",
                        )
                        st.plotly_chart(fig_ida, use_container_width=True, key="fig_tramo_ida")

                        fig_vuelta = _fig_sentido(
                            "vuelta", dem_vuelta,
                            f"VUELTA · {dest_curvo_nombre} → {orig_curvo_nombre}",
                        )
                        st.plotly_chart(fig_vuelta, use_container_width=True, key="fig_tramo_vuelta")
                        if mostrar_alta_demanda:
                            st.caption("🔴 Alta demanda sin servicio · 🟡 Moderada sin servicio")

                        # ── Tabla descargable (ida + vuelta) — mismo conteo que el curvograma ──
                        _tab = pd.DataFrame({"Hora": range(24)})
                        _tab["Viajes telefonía (ida)"]    = _tab["Hora"].map(dem_ida.to_dict()).fillna(0).astype(int)
                        _tab["Viajes telefonía (vuelta)"] = _tab["Hora"].map(dem_vuelta.to_dict()).fillna(0).astype(int)
                        for _lc in lineas_curvo:
                            _ei, _ev = exp_por_linea[_lc]
                            _tab[f"Exp. {_lc} (ida)"]    = _tab["Hora"].map(_ei.to_dict()).fillna(0).astype(int)
                            _tab[f"Exp. {_lc} (vuelta)"] = _tab["Hora"].map(_ev.to_dict()).fillna(0).astype(int)

                        with st.expander("📋 Tabla de datos (ida + vuelta) — descargable", expanded=False):
                            st.dataframe(_tab, use_container_width=True, hide_index=True, height=320)
                            import io as _io
                            _buf_xls = _io.BytesIO()
                            with pd.ExcelWriter(_buf_xls) as _xl:
                                _tab.to_excel(_xl, index=False, sheet_name="Brechas")
                            _fn = (f"brechas_{orig_curvo_nombre}_{dest_curvo_nombre}.xlsx"
                                   .replace(" ", "_").replace("/", "-")
                                   .replace("\u2192", "-").replace("\u21c4", "-").replace("\u2194", "-"))
                            st.download_button(
                                "\u2b07\ufe0f Descargar Excel",
                                data=_buf_xls.getvalue(),
                                file_name=_fn,
                                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                key="dl_curvo_excel",
                            )
                    elif orig_curvo == dest_curvo:
                        st.warning("Selecciona municipios de origen y destino diferentes.")
                    elif not lineas_curvo:
                        st.info("Selecciona al menos una línea.")

                else:
                    st.info("No hay datos de trips con route_short_name disponibles.")

                st.divider()



# ═════════════════════════════════════════════════════════════════════════════
# TAB DIAGNÓSTICO GTFS
# ═════════════════════════════════════════════════════════════════════════════
if gtfs_activo and tab_diagnostico is not None:
    with tab_diagnostico:
        st.subheader("🔬 Diagnóstico de asignación GTFS → distritos MITMA")
        st.caption(
            "Muestra qué paradas se han asignado a distritos MITMA y cuáles han quedado fuera. "
            "Los trips con paradas sin asignar no generan expediciones en el análisis de brechas."
        )

        # ── Debug join (movido desde Brechas) ────────────────────────────────
        if "tabla_brechas" in dir() and not tabla_brechas.empty:
            with st.expander("🔍 Debug join demanda/oferta", expanded=False):
                n_con = (tabla_brechas["oferta_total"] > 0).sum() if "oferta_total" in tabla_brechas.columns else 0
                st.write(f"Pares MITMA: {len(tabla_brechas)} · Con oferta GTFS: {n_con}")
                if "df_od_gtfs_clean" in dir():
                    st.write("IDs GTFS (muestra):", df_od_gtfs_clean["id_origin"].unique()[:8].tolist())
                if "od_mitma_clean" in dir():
                    st.write("IDs MITMA (muestra):", od_mitma_clean["id_origin"].unique()[:8].tolist())

        # ── Bloque 1: KPIs de asignación ────────────────────────────────────
        if gdf_stops_gtfs is not None and not gdf_stops_gtfs.empty:
            n_total   = len(gdf_stops_gtfs)
            n_asig    = int(gdf_stops_gtfs["distrito_id"].notna().sum()) if "distrito_id" in gdf_stops_gtfs.columns else 0
            n_no_asig = n_total - n_asig
            pct_asig  = round(n_asig / max(n_total, 1) * 100, 1)

            c1, c2, c3, c4 = st.columns(4)
            c1.metric("Paradas totales",      n_total)
            c2.metric("Asignadas a distrito", n_asig,    delta=f"{pct_asig}%")
            c3.metric("Sin asignar",          n_no_asig, delta=f"-{100-pct_asig:.1f}%", delta_color="inverse")
            c4.metric("Cobertura paradas",    f"{pct_asig}%")

            st.divider()

            # ── Bloque 2: Mapa de diagnóstico ─────────────────────────────────
            st.markdown("#### Mapa de asignación de paradas")
            st.caption("🟢 Asignada a distrito MITMA · 🔴 Sin asignar (fuera de los polígonos)")

            fig_diag = go.Figure()

            # Polígonos distritos — fondo ligero
            if gdf_mun_distritos is not None and not gdf_mun_distritos.empty:
                import json as _jd
                geojson_all = _jd.loads(gdf_mun_distritos.to_json())
                fig_diag.add_trace(go.Choroplethmapbox(
                    geojson=geojson_all,
                    locations=gdf_mun_distritos.index,
                    z=[1]*len(gdf_mun_distritos),
                    colorscale=[[0,"rgba(59,130,246,0.08)"],[1,"rgba(59,130,246,0.08)"]],
                    showscale=False,
                    marker=dict(line=dict(width=1, color="rgba(59,130,246,0.5)")),
                    hoverinfo="skip",
                ))

            # Paradas asignadas (verde)
            asig = gdf_stops_gtfs[gdf_stops_gtfs["distrito_id"].notna()] if "distrito_id" in gdf_stops_gtfs.columns else pd.DataFrame()
            if not asig.empty:
                hover_asig = [
                    f"✅ {row.get('stop_name', row['stop_id'])}<br>Distrito: {row['distrito_id']}"
                    for _, row in asig.iterrows()
                ]
                fig_diag.add_trace(go.Scattermapbox(
                    lon=asig["stop_lon"].tolist(), lat=asig["stop_lat"].tolist(),
                    mode="markers",
                    marker=dict(size=7, color="#22C55E", opacity=0.8),
                    text=hover_asig, hoverinfo="text",
                    name=f"Asignadas ({len(asig)})",
                ))

            # Paradas sin asignar (rojo)
            no_asig = gdf_stops_gtfs[gdf_stops_gtfs["distrito_id"].isna()] if "distrito_id" in gdf_stops_gtfs.columns else gdf_stops_gtfs
            if not no_asig.empty:
                hover_no = [
                    f"❌ {row.get('stop_name', row['stop_id'])}<br>Sin distrito asignado"
                    for _, row in no_asig.iterrows()
                ]
                fig_diag.add_trace(go.Scattermapbox(
                    lon=no_asig["stop_lon"].tolist(), lat=no_asig["stop_lat"].tolist(),
                    mode="markers",
                    marker=dict(size=9, color="#EF4444", opacity=0.9),
                    text=hover_no, hoverinfo="text",
                    name=f"Sin asignar ({len(no_asig)})",
                ))

            clat_d = float(gdf_stops_gtfs["stop_lat"].median())
            clon_d = float(gdf_stops_gtfs["stop_lon"].median())
            fig_diag.update_layout(
                mapbox=dict(style="carto-positron", center=dict(lat=clat_d, lon=clon_d), zoom=10),
                height=480, margin=dict(l=0, r=0, t=0, b=0),
                legend=dict(orientation="h", y=1.02, x=0),
            )
            st.plotly_chart(fig_diag, use_container_width=True, config={"scrollZoom": True})

            st.divider()

            # ── Bloque 3: Tabla de paradas ────────────────────────────────────
            col_t1, col_t2 = st.columns(2)

            with col_t1:
                st.markdown(f"#### Paradas sin asignar ({len(no_asig)})")
                if not no_asig.empty:
                    cols_show = ["stop_id"] + (["stop_name"] if "stop_name" in no_asig.columns else []) + ["stop_lat", "stop_lon"]
                    st.dataframe(
                        no_asig[cols_show].rename(columns={"stop_id":"ID","stop_name":"Nombre","stop_lat":"Lat","stop_lon":"Lon"}),
                        use_container_width=True, hide_index=True,
                    )
                else:
                    st.success("Todas las paradas están asignadas.")

            with col_t2:
                # Bloque 4: Trips con expediciones no capturadas
                st.markdown("#### Expediciones no capturadas por ruta")
                st.caption("Trips donde la parada inicial o final no tiene distrito MITMA asignado.")

                if not od_trips_gtfs.empty and "distrito_id" in gdf_stops_gtfs.columns:
                    stop_times_raw = feed_gtfs.get("stop_times", pd.DataFrame()) if feed_gtfs else pd.DataFrame()
                    trips_raw      = feed_gtfs.get("trips",      pd.DataFrame()) if feed_gtfs else pd.DataFrame()
                    routes_raw     = feed_gtfs.get("routes",     pd.DataFrame()) if feed_gtfs else pd.DataFrame()

                    if not stop_times_raw.empty and not trips_raw.empty:
                        stop_times_raw["stop_sequence"] = pd.to_numeric(stop_times_raw["stop_sequence"], errors="coerce")
                        st_sorted = stop_times_raw.sort_values(["trip_id","stop_sequence"])
                        mapa_dist = gdf_stops_gtfs.set_index("stop_id")["distrito_id"].to_dict() if "stop_id" in gdf_stops_gtfs.columns else {}

                        primeros = st_sorted.groupby("trip_id").first().reset_index()[["trip_id","stop_id"]].rename(columns={"stop_id":"stop_ini"})
                        ultimos  = st_sorted.groupby("trip_id").last().reset_index()[["trip_id","stop_id"]].rename(columns={"stop_id":"stop_fin"})
                        trips_od = primeros.merge(ultimos, on="trip_id")
                        trips_od["dist_ini"] = trips_od["stop_ini"].map(mapa_dist)
                        trips_od["dist_fin"] = trips_od["stop_fin"].map(mapa_dist)
                        trips_od["capturado"] = trips_od["dist_ini"].notna() & trips_od["dist_fin"].notna()

                        # Añadir ruta
                        if "route_id" in trips_raw.columns:
                            trips_od = trips_od.merge(trips_raw[["trip_id","route_id"]].drop_duplicates("trip_id"), on="trip_id", how="left")
                            if not routes_raw.empty and "route_short_name" in routes_raw.columns:
                                trips_od = trips_od.merge(routes_raw[["route_id","route_short_name"]].drop_duplicates("route_id"), on="route_id", how="left")

                        col_ruta = "route_short_name" if "route_short_name" in trips_od.columns else "route_id"
                        resumen_cap = (
                            trips_od.groupby(col_ruta)
                            .agg(
                                total_trips    = ("trip_id",    "count"),
                                capturados     = ("capturado",  "sum"),
                            )
                            .reset_index()
                        )
                        resumen_cap["no_capturados"] = resumen_cap["total_trips"] - resumen_cap["capturados"]
                        resumen_cap["cobertura_%"]   = (resumen_cap["capturados"] / resumen_cap["total_trips"] * 100).round(1)
                        resumen_cap = resumen_cap.sort_values("cobertura_%")

                        st.dataframe(
                            resumen_cap.rename(columns={
                                col_ruta:        "Ruta",
                                "total_trips":   "Trips totales",
                                "capturados":    "Capturados",
                                "no_capturados": "No capturados",
                                "cobertura_%":   "Cobertura %",
                            }),
                            use_container_width=True, hide_index=True,
                        )
                    else:
                        st.info("No hay datos de stop_times disponibles.")
                else:
                    st.info("Carga un GTFS con datos de trips para ver este análisis.")

        # Municipios cubiertos
        st.markdown("---")
        st.markdown("#### Municipios cubiertos por el GTFS")
        nombres_mun = gdf_zones.set_index("id_base")["name"].to_dict()
        df_muns = pd.DataFrame({
            "Código INE": municipios_gtfs,
            "Municipio":  [nombres_mun.get(m, m) for m in municipios_gtfs],
        })
        st.dataframe(df_muns, use_container_width=True, hide_index=True)



# ═════════════════════════════════════════════════════════════════════════════
# TAB INFO
# ═════════════════════════════════════════════════════════════════════════════
with tab_info:
    from datetime import datetime as _dt
    st.subheader("Información del dashboard")
    st.markdown("**Dashboard Análisis de Movilidad v.1** — Demanda (telefonía móvil) + Oferta (GTFS). El GTFS define el ámbito geográfico automáticamente.")
    st.markdown("---")
    st.markdown("### 📅 Datos en caché")
    from pathlib import Path as _Path
    from config import CACHE_DIR as _CD
    cache = _Path(_CD)
    _dias = ["Lunes","Martes","Miércoles","Jueves","Viernes","Sábado","Domingo"]
    _meses = ["","Enero","Febrero","Marzo","Abril","Mayo","Junio","Julio","Agosto","Septiembre","Octubre","Noviembre","Diciembre"]
    def _lf(s):
        try:
            d = _dt.strptime(s,"%Y-%m-%d"); return f"{_dias[d.weekday()]} {d.day} {_meses[d.month]} {d.year}"
        except: return s

    c1,c2 = st.columns(2)
    with c1:
        st.markdown("**Municipios**")
        fs = sorted(cache.glob("Viajes_municipios_*.parquet"))
        for f in fs:
            p = f.stem.split("_")
            try: st.markdown(f"- {_lf(p[2])} {'→ '+_lf(p[3]) if p[2]!=p[3] else ''} ({f.stat().st_size/1e6:.0f} MB)")
            except: st.markdown(f"- {f.name}")
        if not fs: st.caption("Sin datos")
    with c2:
        st.markdown("**Distritos**")
        fs = sorted(cache.glob("Viajes_distritos_*.parquet"))
        for f in fs:
            p = f.stem.split("_")
            try: st.markdown(f"- {_lf(p[2])} {'→ '+_lf(p[3]) if p[2]!=p[3] else ''} ({f.stat().st_size/1e6:.0f} MB)")
            except: st.markdown(f"- {f.name}")
        if not fs: st.caption("Sin datos")

    st.markdown("---")
    st.markdown("### 🚌 Flujo GTFS")
    st.markdown("""
1. **Sube un ZIP GTFS** en el sidebar (Optibus, NAP España, etc.)
2. La app **detecta automáticamente** qué municipios MITMA cubre el feed (spatial join de paradas)
3. **Carga los datos MITMA** de esa zona para el periodo seleccionado
4. **Pestaña "Red GTFS"**: mapa de líneas + paradas coloreadas por asignación + ranking de rutas
5. **Pestaña "Brechas"**: cruce viajes telefonía / oferta GTFS por par de distritos
    """)
    st.markdown("---")
    st.markdown("### 📡 Fuentes")
    st.markdown("""
| Fuente | Descripción |
|--------|-------------|
| **MITMA Open Data** | Matrices OD telefonía móvil — [movilidad-opendata.mitma.es](https://movilidad-opendata.mitma.es) |
| **pySpainMobility** | Librería acceso MITMA — [GitHub](https://github.com/pySpainMobility/pySpainMobility) |
| **NAP España** | GTFS abiertos — [nap.transportes.gob.es](https://nap.transportes.gob.es) |
    """)
    st.markdown("---")
    st.markdown("✉️ [eneko.quintanilla@mobilityado.com](mailto:eneko.quintanilla@mobilityado.com) · [proyectos.movilidad@mobilityado.com](mailto:proyectos.movilidad@mobilityado.com) · Desarrollado con Python · Streamlit · Plotly")

st.divider()
st.caption("Dashboard Análisis de Movilidad v.1 · proyectos.movilidad@mobilityado.com · Avanza MobilityADO")
