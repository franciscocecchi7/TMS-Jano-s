import math
import json
import gdown
import folium
import tempfile
import streamlit as st
import pandas as pd
from datetime import datetime, date
from pathlib import Path
from io import BytesIO
from collections import defaultdict
from streamlit_folium import st_folium

# ============================================================
# TMS JANOS v14 - Interfaz Visual + Consolidación de Rutas
# Mejoras sobre v13:
#   + Consolidación de viajes en rutas eficientes
#     1) Mismo origen + destinos cercanos
#     2) Mismo destino + orígenes cercanos
#     3) Misma zona (todos los puntos dentro del umbral)
#   + Ruta óptima por nearest-neighbor dentro de cada viaje
#   + Umbral de distancia configurable
# ============================================================

st.set_page_config(
    page_title="TMS JANOS v14",
    page_icon="🚛",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown("""
<style>
    .route-card {
        background: #f0f7ff;
        border-left: 4px solid #1f77b4;
        border-radius: 6px;
        padding: 0.8rem 1rem;
        margin-bottom: 0.6rem;
    }
    .route-stops { font-size: 1.05rem; font-weight: 600; color: #1a1a2e; }
    .route-meta  { font-size: 0.85rem; color: #555; margin-top: 0.3rem; }
</style>
""", unsafe_allow_html=True)

DIAS = ["Lunes", "Martes", "Miercoles", "Jueves", "Viernes", "Sabado", "Domingo"]
WEEKDAY_TO_DIA = {0: "Lunes", 1: "Martes", 2: "Miercoles", 3: "Jueves",
                  4: "Viernes", 5: "Sabado", 6: "Domingo"}


# ─────────────────────────────────────────────
# UTILIDADES GENERALES
# ─────────────────────────────────────────────

def detect_current_day():
    return WEEKDAY_TO_DIA[datetime.today().weekday()]


def haversine(lat1, lon1, lat2, lon2):
    R = 6371
    lat1, lon1, lat2, lon2 = map(math.radians, [float(lat1), float(lon1), float(lat2), float(lon2)])
    dlat, dlon = lat2 - lat1, lon2 - lon1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


# ─────────────────────────────────────────────
# MÓDULO DE COSTOS MONETARIOS
# ─────────────────────────────────────────────

def calcular_costo_ruta(km, costo_km, costo_peaje, tarifa_hora, velocidad):
    """
    Costo total de una ruta:
      - Combustible/depreciación: km × costo_km
      - Peaje (fijo por salida): costo_peaje
      - Mano de obra: (km / velocidad) horas × tarifa_hora
    """
    costo_combustible = km * costo_km
    costo_mano_obra   = (km / max(velocidad, 1)) * tarifa_hora
    return round(costo_combustible + costo_peaje + costo_mano_obra, 2)


def agregar_costos_a_movimientos(df_mov, rutas_dia, costo_km, costo_peaje, tarifa_hora, velocidad):
    """Agrega columna Costo_ARS a los dataframes de movimientos y rutas."""
    if df_mov.empty:
        df_mov = df_mov.copy()
        df_mov["Costo_ARS"] = []
        return df_mov

    df_mov = df_mov.copy()
    df_mov["Costo_ARS"] = df_mov["Km"].apply(
        lambda km: calcular_costo_ruta(km, costo_km, costo_peaje, tarifa_hora, velocidad)
    )
    return df_mov


# ─────────────────────────────────────────────
# HISTORIAL PERSISTENTE
# ─────────────────────────────────────────────

HISTORIAL_PATH = Path(__file__).parent / "historial_tms_janos.json"


def cargar_historial():
    if HISTORIAL_PATH.exists():
        try:
            with open(HISTORIAL_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []


def guardar_ejecucion(registro):
    historial = cargar_historial()
    historial.append(registro)
    with open(HISTORIAL_PATH, "w", encoding="utf-8") as f:
        json.dump(historial, f, ensure_ascii=False, indent=2)


def construir_registro(dia_inicio, active_days, movimientos_dia, rutas_dia,
                       imposibles, costo_km, costo_peaje, tarifa_hora, velocidad):
    """Construye el dict que se guarda en el historial."""
    total_km   = sum(
        movimientos_dia[d]["Km"].sum() for d in active_days
        if not movimientos_dia[d].empty
    )
    total_mov  = sum(len(movimientos_dia[d]) for d in active_days)
    total_rutas= sum(len(rutas_dia[d]) for d in active_days)
    total_costo= calcular_costo_ruta(total_km, costo_km, costo_peaje * total_rutas, tarifa_hora, velocidad)

    costo_por_dia = {}
    for d in active_days:
        df = movimientos_dia[d]
        if df.empty:
            costo_por_dia[d] = 0
            continue
        km_d  = df["Km"].sum()
        nrutas= len(rutas_dia[d])
        costo_por_dia[d] = calcular_costo_ruta(km_d, costo_km, costo_peaje * nrutas, tarifa_hora, velocidad)

    costo_por_item = {}
    for d in active_days:
        df = movimientos_dia[d]
        if df.empty:
            continue
        for item, grp in df.groupby("Item"):
            km_i = grp["Km"].sum()
            costo_por_item[item] = costo_por_item.get(item, 0) + calcular_costo_ruta(
                km_i, costo_km, 0, tarifa_hora, velocidad
            )

    return {
        "fecha":            date.today().isoformat(),
        "dia_inicio":       dia_inicio,
        "movimientos":      total_mov,
        "km_totales":       round(total_km, 2),
        "rutas":            total_rutas,
        "imposibles":       len(imposibles),
        "costo_total":      round(total_costo, 2),
        "costo_por_dia":    {k: round(v, 2) for k, v in costo_por_dia.items()},
        "costo_por_item":   {k: round(v, 2) for k, v in costo_por_item.items()},
        "params": {
            "costo_km": costo_km, "costo_peaje": costo_peaje,
            "tarifa_hora": tarifa_hora, "velocidad": velocidad
        }
    }


def historial_a_dataframe(historial):
    if not historial:
        return pd.DataFrame()
    rows = []
    for h in historial:
        rows.append({
            "Fecha":       h["fecha"],
            "Día_inicio":  h.get("dia_inicio", ""),
            "Movimientos": h.get("movimientos", 0),
            "Km":          h.get("km_totales", 0),
            "Rutas":       h.get("rutas", 0),
            "Imposibles":  h.get("imposibles", 0),
            "Costo_ARS":   h.get("costo_total", 0),
        })
    df = pd.DataFrame(rows)
    df["Fecha"] = pd.to_datetime(df["Fecha"])
    return df.sort_values("Fecha")


# ─────────────────────────────────────────────
# MOTOR DE RECOMENDACIONES ESTRATÉGICAS
# ─────────────────────────────────────────────

def analizar_hubs_potenciales(balance_df, dist, costo_km, tarifa_hora, velocidad):
    """
    Identifica salones con superávit consistente en múltiples ítems.
    Estima el ahorro si se usan como hub de distribución zonal.
    Un hub reduce km porque los camiones cargan/descargan en un punto
    central en vez de hacer múltiples viajes punto a punto.
    """
    balance = normalizar_balance(balance_df)
    salones = balance["Salon"].unique()
    items   = balance["Item"].unique()
    recomendaciones = []

    for salon in salones:
        superavit_total = 0
        items_con_superavit = 0
        for item in items:
            mask = (balance["Salon"] == salon) & (balance["Item"] == item)
            if not mask.any():
                continue
            vals = [balance.loc[mask, d].values[0] for d in DIAS]
            avg  = sum(v for v in vals if v > 0) / max(1, sum(1 for v in vals if v > 0))
            if avg > 0:
                superavit_total += avg
                items_con_superavit += 1

        if items_con_superavit < 2:
            continue

        # Estimar km que se ahorrarían si este salón fuera hub de su zona (radio 15km)
        salones_zona = [
            s for s in salones
            if s != salon and dist.get((salon, s), float("inf")) <= 15
        ]
        if len(salones_zona) < 2:
            continue

        # Km actuales estimados: viajes directos entre pares de salones de la zona
        km_sin_hub = sum(
            dist.get((a, b), 0)
            for a in salones_zona for b in salones_zona if a != b
        ) / max(1, len(salones_zona))

        # Km con hub: todos pasan por el hub
        km_con_hub = sum(
            dist.get((salon, s), 0) * 2
            for s in salones_zona
        ) / max(1, len(salones_zona))

        ahorro_km_semana  = max(0, km_sin_hub - km_con_hub)
        ahorro_ars_semana = calcular_costo_ruta(ahorro_km_semana, costo_km, 0, tarifa_hora, velocidad)
        ahorro_ars_mes    = ahorro_ars_semana * 4

        if ahorro_ars_semana > 0:
            recomendaciones.append({
                "Salon":              salon,
                "Items_superavit":    items_con_superavit,
                "Salones_zona":       len(salones_zona),
                "Ahorro_km_semana":   round(ahorro_km_semana, 1),
                "Ahorro_ARS_semana":  round(ahorro_ars_semana, 0),
                "Ahorro_ARS_mes":     round(ahorro_ars_mes, 0),
                "Recomendacion": (
                    f"Usar **{salon}** como hub de distribución para {len(salones_zona)} salones cercanos "
                    f"ahorraría ≈ **{ahorro_km_semana:.0f} km/semana** "
                    f"= **${ahorro_ars_mes:,.0f}/mes**"
                )
            })

    return sorted(recomendaciones, key=lambda x: x["Ahorro_ARS_mes"], reverse=True)[:5]


def analizar_compras_recomendadas(balance_df, imposibles_df, costo_km, tarifa_hora, velocidad):
    """
    Para cada ítem con déficits imposibles recurrentes, calcula:
    - Cuántas unidades adicionales se necesitan
    - Cuántos movimientos se eliminarían
    - Cuánto costaría el stock extra vs cuánto se ahorra en logística
    """
    if imposibles_df.empty:
        return []

    balance  = normalizar_balance(balance_df)
    recomendaciones = []
    km_medio_movimiento = 15  # estimado conservador

    for item, grp in imposibles_df.groupby("Item"):
        total_faltante = grp["No_cubierto"].sum()
        movimientos_eliminados = len(grp)
        ahorro_logistica = calcular_costo_ruta(
            km_medio_movimiento * movimientos_eliminados,
            costo_km, 0, tarifa_hora, velocidad
        )

        # Días más críticos
        dias_criticos = grp.groupby("Dia")["No_cubierto"].sum().nlargest(3)
        dias_str = ", ".join(f"{d} ({int(v)} u.)" for d, v in dias_criticos.items())

        recomendaciones.append({
            "Item":                  item,
            "Unidades_faltantes":    int(total_faltante),
            "Movimientos_imposibles":movimientos_eliminados,
            "Ahorro_logistica_ARS":  round(ahorro_logistica, 0),
            "Dias_criticos":         dias_str,
            "Recomendacion": (
                f"Comprando **{int(total_faltante)} unidades** adicionales de **{item}**, "
                f"se eliminarían **{movimientos_eliminados} movimientos imposibles** "
                f"en días: {dias_str} → ahorro logístico estimado: **${ahorro_logistica:,.0f}/semana**"
            )
        })

    return sorted(recomendaciones, key=lambda x: x["Ahorro_logistica_ARS"], reverse=True)


# ─────────────────────────────────────────────
# VALIDACIÓN DEL EXCEL
# ─────────────────────────────────────────────

def validate_excel(xls):
    errors = []
    for sheet in ["Salones", "Balance_Diario_Control"]:
        if sheet not in xls.sheet_names:
            errors.append(f"Falta la hoja **'{sheet}'**")
    if errors:
        return errors

    salones = xls.parse("Salones")
    salones.columns = [str(c).strip() for c in salones.columns]
    for col in ["Salon", "Latitud", "Longitud"]:
        if col not in salones.columns:
            errors.append(f"Falta la columna **'{col}'** en la hoja *Salones*")

    balance = xls.parse("Balance_Diario_Control")
    balance.columns = [str(c).strip() for c in balance.columns]
    for col in ["Salon", "Item"] + DIAS:
        if col not in balance.columns:
            errors.append(f"Falta la columna **'{col}'** en la hoja *Balance_Diario_Control*")

    return errors


# ─────────────────────────────────────────────
# DISTANCIAS
# ─────────────────────────────────────────────

def calcular_distancias(salones):
    dist = {}
    salones = salones.copy()
    salones.columns = [str(c).strip() for c in salones.columns]
    salones["Salon"] = salones["Salon"].astype(str).str.strip()
    salones["Latitud"] = pd.to_numeric(salones["Latitud"], errors="coerce")
    salones["Longitud"] = pd.to_numeric(salones["Longitud"], errors="coerce")
    for _, a in salones.iterrows():
        for _, b in salones.iterrows():
            dist[(a["Salon"], b["Salon"])] = haversine(
                a["Latitud"], a["Longitud"], b["Latitud"], b["Longitud"]
            )
    return dist


# ─────────────────────────────────────────────
# NORMALIZACIÓN DE BALANCE
# ─────────────────────────────────────────────

def normalizar_balance(balance):
    balance = balance.copy()
    balance.columns = [str(c).strip() for c in balance.columns]
    balance["Salon"] = balance["Salon"].astype(str).str.strip()
    balance["Item"] = balance["Item"].astype(str).str.strip()
    for d in DIAS:
        balance[d] = pd.to_numeric(balance[d], errors="coerce").fillna(0).round().astype(int)
    return balance.reset_index(drop=True)


# ─────────────────────────────────────────────
# MEJORA 1: STOCK REAL VS. PROYECTADO
# ─────────────────────────────────────────────

def apply_real_stock(balance, real_stock_df, dia_inicio):
    balance = balance.copy()
    day_idx = DIAS.index(dia_inicio)
    dias_futuros = DIAS[day_idx:]

    for _, row in real_stock_df.iterrows():
        salon = str(row["Salon"]).strip()
        item  = str(row["Item"]).strip()
        real_val = int(row["Stock_Real"])
        mask = (balance["Salon"] == salon) & (balance["Item"] == item)
        if not mask.any():
            continue
        idx = balance[mask].index[0]
        delta = real_val - int(balance.at[idx, dia_inicio])
        if delta == 0:
            continue
        for d in dias_futuros:
            balance.at[idx, d] = int(balance.at[idx, d]) + delta
    return balance


# ─────────────────────────────────────────────
# FUNCIONES DE BALANCE
# ─────────────────────────────────────────────

def stable_surplus(balance, idx, active_days, start_pos):
    vals = [int(balance.at[idx, d]) for d in active_days[start_pos:]]
    return max(0, min(vals)) if vals else 0

def current_surplus(balance, idx, active_days, pos):
    return max(0, int(balance.at[idx, active_days[pos]]))

def current_deficit(balance, idx, active_days, pos):
    v = int(balance.at[idx, active_days[pos]])
    return abs(v) if v < 0 else 0

def contiguous_future_deficit_window(balance, idx, active_days, start_pos):
    deficits, dias = [], []
    for d in active_days[start_pos:]:
        v = int(balance.at[idx, d])
        if v < 0:
            deficits.append(abs(v))
            dias.append(d)
        else:
            if deficits:
                break
    return (max(deficits), dias) if deficits else (0, [])

def apply_move(balance, idx_o, idx_d, qty, active_days, start_pos):
    for d in active_days[start_pos:]:
        balance.at[idx_o, d] = int(balance.at[idx_o, d]) - int(qty)
        balance.at[idx_d, d] = int(balance.at[idx_d, d]) + int(qty)


# ─────────────────────────────────────────────
# REGISTRAR MOVIMIENTOS (con capacidad camión)
# ─────────────────────────────────────────────

def registrar_movimiento(item, salon_o, salon_d, qty, km, motivo, cap_camion):
    movimientos = []
    if cap_camion and cap_camion > 0:
        restante = qty
        while restante > 0:
            carga = min(cap_camion, restante)
            movimientos.append({"Item": item, "Origen": salon_o, "Destino": salon_d,
                                 "Cantidad": int(carga), "Km": round(km, 2), "Motivo": motivo})
            restante -= carga
    else:
        movimientos.append({"Item": item, "Origen": salon_o, "Destino": salon_d,
                             "Cantidad": int(qty), "Km": round(km, 2), "Motivo": motivo})
    return movimientos


# ─────────────────────────────────────────────
# COBERTURA DÍA ACTUAL
# ─────────────────────────────────────────────

def cover_current_day(balance, item, active_days, pos, dist, cap_camion):
    day = active_days[pos]
    df_item = balance[balance["Item"] == item]
    origins = [idx for idx, row in df_item.iterrows() if int(row[day]) > 0]
    dests   = [idx for idx, row in df_item.iterrows() if int(row[day]) < 0]

    movimientos, imposibles = [], []
    dests.sort(key=lambda idx: current_deficit(balance, idx, active_days, pos), reverse=True)

    for idx_d in dests:
        demanda = current_deficit(balance, idx_d, active_days, pos)
        demanda_original = demanda
        salon_d = balance.at[idx_d, "Salon"]

        while demanda > 0:
            candidatos = []
            for idx_o in origins:
                oferta_hoy = current_surplus(balance, idx_o, active_days, pos)
                if oferta_hoy <= 0:
                    continue
                salon_o = balance.at[idx_o, "Salon"]
                km      = dist[(salon_o, salon_d)]
                estable = stable_surplus(balance, idx_o, active_days, pos)
                usa_no_estable = 1 if estable <= 0 else 0
                candidatos.append(((usa_no_estable, km, -estable), idx_o, oferta_hoy, estable, km))

            if not candidatos:
                imposibles.append({
                    "Item": item,
                    "Salon": salon_d,
                    "Dia": day,
                    "Deficit_total": demanda_original,
                    "Cubierto": demanda_original - demanda,
                    "No_cubierto": demanda,
                    "Motivo": f"⚠️ Cantidad de {item} insuficiente para cubrir demanda del {day}"
                })
                break

            candidatos.sort(key=lambda x: x[0])
            _, idx_o, oferta_hoy, estable, km = candidatos[0]
            qty = min(oferta_hoy, demanda)
            if estable > 0:
                qty = min(qty, estable)
            if qty <= 0:
                origins = [x for x in origins if x != idx_o]
                continue

            salon_o = balance.at[idx_o, "Salon"]
            apply_move(balance, idx_o, idx_d, qty, active_days, pos)
            movimientos += registrar_movimiento(item, salon_o, salon_d, qty, km,
                                                f"Cobertura día actual ({day})", cap_camion)
            demanda -= qty

    return movimientos, imposibles


# ─────────────────────────────────────────────
# ADELANTO SEMANAL
# ─────────────────────────────────────────────

def anticipate_week(balance, item, active_days, pos, dist, cap_camion):
    """
    Adelanta ítems para cubrir déficits futuros.
    - Prioriza por el DÍA MÁS PRÓXIMO con déficit (no por magnitud)
      → garantiza que Viernes siempre se atiende antes que Sábado
    - NO registra imposibles: si no hay stock estable para adelantar,
      el día correspondiente lo cubrirá con cover_current_day.
      Solo se registra imposible real si la demanda > oferta total.
    """
    df_item = balance[balance["Item"] == item]
    movimientos = []

    future_destinations = []
    for idx, _ in df_item.iterrows():
        max_def, dias_def = contiguous_future_deficit_window(balance, idx, active_days, pos + 1)
        if max_def > 0:
            # Priorizar por índice del primer día con déficit (más próximo primero)
            primer_dia_idx = active_days.index(dias_def[0]) if dias_def else 999
            future_destinations.append((idx, max_def, dias_def, primer_dia_idx))

    # Ordenar: primero el déficit más próximo, en empate el mayor déficit
    future_destinations.sort(key=lambda x: (x[3], -x[1]))

    for idx_d, max_def, dias_def, _ in future_destinations:
        salon_d = balance.at[idx_d, "Salon"]
        remaining = max_def

        while remaining > 0:
            candidatos = []
            for idx_o, _ in df_item.iterrows():
                if idx_o == idx_d:
                    continue
                estable = stable_surplus(balance, idx_o, active_days, pos)
                if estable <= 0:
                    continue
                salon_o = balance.at[idx_o, "Salon"]
                km = dist[(salon_o, salon_d)]
                candidatos.append(((km, -estable), idx_o, estable, km))

            if not candidatos:
                # Sin stock estable para adelantar — cover_current_day lo intentará
                # en el día correspondiente. No es un imposible real todavía.
                break

            candidatos.sort(key=lambda x: x[0])
            _, idx_o, estable, km = candidatos[0]
            qty = min(remaining, estable)
            if qty <= 0:
                break

            salon_o = balance.at[idx_o, "Salon"]
            apply_move(balance, idx_o, idx_d, qty, active_days, pos)
            movimientos += registrar_movimiento(item, salon_o, salon_d, qty, km,
                                                f"Adelanto para {' / '.join(dias_def)}", cap_camion)
            remaining -= qty

    return movimientos


# ─────────────────────────────────────────────
# CONSOLIDACIÓN DE MOVIMIENTOS (mismo par O-D)
# ─────────────────────────────────────────────

def consolidar_movimientos(df):
    if df.empty:
        return df
    df = df.groupby(["Item", "Origen", "Destino", "Motivo"], as_index=False).agg(
        Cantidad=("Cantidad", "sum"), Km=("Km", "first")
    )
    return df[["Item", "Origen", "Destino", "Cantidad", "Km", "Motivo"]]


# ─────────────────────────────────────────────
# CONSOLIDACIÓN DE RUTAS EFICIENTES (NUEVO)
# ─────────────────────────────────────────────

def pickup_delivery_route(movements_df, dist):
    """
    Ordena las paradas respetando: el origen se visita SIEMPRE antes que el destino.
    Algoritmo greedy con restricciones de precedencia.
    """
    if movements_df.empty:
        return [], 0.0

    # Mapear qué paradas deben visitarse ANTES de cada destino
    prereqs = {}   # stop -> set of stops que deben precederlo
    for _, m in movements_df.iterrows():
        o, d = m["Origen"], m["Destino"]
        prereqs.setdefault(d, set()).add(o)

    # Todos los puntos únicos (primero orígenes, para asegurar buen punto de inicio)
    all_stops = list(dict.fromkeys(
        movements_df["Origen"].tolist() + movements_df["Destino"].tolist()
    ))

    # Punto de inicio: el salón con más pickups
    origen_counts = movements_df["Origen"].value_counts()
    start = origen_counts.index[0]

    visited  = {start}
    route    = [start]
    remaining = [s for s in all_stops if s != start]
    current  = start
    total_km = 0.0

    while remaining:
        # Solo los pasos donde ya visitamos todos sus prerrequisitos
        feasible = [s for s in remaining if prereqs.get(s, set()).issubset(visited)]
        if not feasible:
            feasible = remaining   # fallback: no debería ocurrir con datos válidos

        nearest = min(feasible, key=lambda s: dist.get((current, s), float("inf")))
        total_km += dist.get((current, nearest), 0.0)
        route.append(nearest)
        visited.add(nearest)
        remaining.remove(nearest)
        current = nearest

    return route, round(total_km, 2)


# Alias para compatibilidad interna (solo se usa para puntos sin restricciones)
def nearest_neighbor_route(points, dist):
    if not points:
        return [], 0.0
    points = list(dict.fromkeys(points))
    if len(points) == 1:
        return points, 0.0
    route = [points[0]]
    remaining = points[1:]
    total_km = 0.0
    while remaining:
        last = route[-1]
        nearest = min(remaining, key=lambda p: dist.get((last, p), float("inf")))
        total_km += dist.get((last, nearest), 0.0)
        route.append(nearest)
        remaining.remove(nearest)
    return route, round(total_km, 2)


def _union_find_union(parent, x, y):
    px, py = _union_find_find(parent, x), _union_find_find(parent, y)
    if px != py:
        parent[px] = py

def _union_find_find(parent, x):
    while parent[x] != x:
        parent[x] = parent[parent[x]]
        x = parent[x]
    return x


def _cluster_movimientos_por_proximidad(movs, dist, umbral_km, max_paradas):
    """
    Agrupa movimientos respetando 3 criterios con checks geográficos correctos:
      1) Origen compartido + todos los destinos dentro de umbral_km entre sí
      2) Destino compartido + todos los orígenes dentro de umbral_km entre sí
         (NO se chequea dist origen→destino, solo dispersión de orígenes)
      3) Todos los stops (orígenes + destinos) dentro de umbral_km entre sí
    Siempre: stops combinados ≤ max_paradas.
    """
    n = len(movs)
    parent = list(range(n))
    criterios = {}

    # Trackear orígenes, destinos y stops por cluster (indexados por root)
    c_origins = [{row["Origen"]} for _, row in movs.iterrows()]
    c_dests   = [{row["Destino"]} for _, row in movs.iterrows()]
    c_stops   = [{row["Origen"], row["Destino"]} for _, row in movs.iterrows()]

    def spread(point_set):
        """Máxima distancia entre cualquier par de puntos del conjunto."""
        pts = list(point_set)
        if len(pts) <= 1:
            return 0.0
        return max(dist.get((a, b), 0.0) for a in pts for b in pts if a != b)

    for i in range(n):
        for j in range(i + 1, n):
            ri = _union_find_find(parent, i)
            rj = _union_find_find(parent, j)
            if ri == rj:
                continue

            oi, di = c_origins[ri], c_dests[ri]
            oj, dj = c_origins[rj], c_dests[rj]
            combined_stops = c_stops[ri] | c_stops[rj]

            if len(combined_stops) > max_paradas:
                continue

            criterio = None

            # Criterio 1: origen compartido + destinos cercanos entre sí
            if oi & oj:
                if spread(di | dj) <= umbral_km:
                    criterio = "Mismo origen + destinos cercanos"

            # Criterio 2: destino compartido + orígenes cercanos entre sí
            # Solo chequeamos dispersión de orígenes, NO la distancia al destino
            if criterio is None and di & dj:
                if spread(oi | oj) <= umbral_km:
                    criterio = "Mismo destino + orígenes cercanos"

            # Criterio 3: todos los stops en la misma zona geográfica
            if criterio is None:
                if spread(combined_stops) <= umbral_km:
                    criterio = "Misma zona geográfica"

            if criterio:
                criterios[(min(i, j), max(i, j))] = criterio
                _union_find_union(parent, i, j)
                new_root = _union_find_find(parent, i)
                c_origins[new_root] = oi | oj
                c_dests[new_root]   = di | dj
                c_stops[new_root]   = combined_stops

    clusters = defaultdict(list)
    for i in range(n):
        clusters[_union_find_find(parent, i)].append(i)

    resultado = []
    for _, indices in clusters.items():
        crit_list = [
            criterios.get((min(a, b), max(a, b)), "")
            for a in indices for b in indices if a != b
        ]
        criterio_p = max(set(crit_list), key=crit_list.count) if crit_list else "Movimiento único"
        resultado.append((movs.iloc[indices].reset_index(drop=True), criterio_p))

    return resultado


def _merge_rutas_con_paradas_compartidas(clusters_info, max_paradas, dist, umbral_km):
    """
    Fusiona rutas que comparten paradas usando los mismos 3 criterios
    con checks geográficos correctos (orígenes y destinos por separado).
    Siempre usa stops_per[find(i)] para evitar datos stale.
    """
    n = len(clusters_info)
    if n == 0:
        return clusters_info

    parent = list(range(n))
    c_origins = [set(df["Origen"].tolist()) for df, _ in clusters_info]
    c_dests   = [set(df["Destino"].tolist()) for df, _ in clusters_info]
    c_stops   = [set(df["Origen"].tolist()) | set(df["Destino"].tolist()) for df, _ in clusters_info]

    def spread(point_set):
        pts = list(point_set)
        if len(pts) <= 1:
            return 0.0
        return max(dist.get((a, b), 0.0) for a in pts for b in pts if a != b)

    for i in range(n):
        for j in range(i + 1, n):
            ri = _union_find_find(parent, i)
            rj = _union_find_find(parent, j)
            if ri == rj:
                continue

            oi, di, si = c_origins[ri], c_dests[ri], c_stops[ri]
            oj, dj, sj = c_origins[rj], c_dests[rj], c_stops[rj]
            combined_stops = si | sj

            if len(combined_stops) > max_paradas:
                continue

            criterio = None

            if oi & oj:  # origen compartido + destinos cercanos
                if spread(di | dj) <= umbral_km:
                    criterio = "Mismo origen + destinos cercanos"

            if criterio is None and di & dj:  # destino compartido + orígenes cercanos
                if spread(oi | oj) <= umbral_km:
                    criterio = "Mismo destino + orígenes cercanos"

            if criterio is None:  # misma zona
                if spread(combined_stops) <= umbral_km:
                    criterio = "Misma zona geográfica"

            if not criterio:
                continue

            _union_find_union(parent, i, j)
            new_root = _union_find_find(parent, i)
            c_origins[new_root] = oi | oj
            c_dests[new_root]   = di | dj
            c_stops[new_root]   = combined_stops

    merged = defaultdict(list)
    for i in range(n):
        merged[_union_find_find(parent, i)].append(i)

    resultado = []
    for group_indices in merged.values():
        dfs   = [clusters_info[k][0] for k in group_indices]
        crits = [clusters_info[k][1] for k in group_indices]
        df_merged   = pd.concat(dfs, ignore_index=True)
        crit_merged = max(set(crits), key=crits.count)
        resultado.append((df_merged, crit_merged))

    return resultado


def build_itinerario(movs_df, route_order):
    """
    Paso 3: genera el itinerario stop-by-stop.
    En cada parada indica qué cargar y qué dejar,
    incluyendo el destino/origen de cada movimiento.
    """
    itinerario = []
    for stop in route_order:
        cargar, dejar = [], []

        for _, m in movs_df[movs_df["Origen"] == stop].iterrows():
            cargar.append(f"{int(m['Cantidad'])} {m['Item']} → {m['Destino']}")

        for _, m in movs_df[movs_df["Destino"] == stop].iterrows():
            dejar.append(f"{int(m['Cantidad'])} {m['Item']} (de {m['Origen']})")

        if cargar or dejar:
            itinerario.append({"parada": stop, "cargar": cargar, "dejar": dejar})

    return itinerario


def consolidar_rutas(df_mov, dist, umbral_km=10):
    """
    Consolida movimientos en rutas eficientes en 3 pasos:
      1) Agrupa movimientos por proximidad (mismo origen/destino/zona)
      2) Fusiona rutas que comparten paradas
      3) Calcula orden óptimo (nearest-neighbor) e itinerario por parada
    """
    if df_mov.empty:
        return pd.DataFrame(columns=[
            "Ruta", "Paradas_Ordenadas", "Cant_Paradas",
            "Items_Transportados", "Km_Ruta", "Criterio"
        ])

def consolidar_rutas(df_mov, dist, umbral_km=10, max_paradas=8):
    """
    Consolida movimientos en rutas eficientes en 3 pasos:
      1) Agrupa por proximidad (mismo origen/destino/zona)
      2) Fusiona rutas con paradas compartidas (respeta max_paradas)
      3) Ordena con pickup-before-delivery e itinerario stop-by-stop
    """
    if df_mov.empty:
        return pd.DataFrame(columns=[
            "Ruta", "Paradas_Ordenadas", "Cant_Paradas",
            "Items_Transportados", "Km_Ruta", "Criterio"
        ])

    movs = df_mov.reset_index(drop=True)
    clusters_info = _cluster_movimientos_por_proximidad(movs, dist, umbral_km, max_paradas)
    clusters_info = _merge_rutas_con_paradas_compartidas(clusters_info, max_paradas, dist, umbral_km)

    rutas = []
    for ruta_num, (cluster_movs, criterio_principal) in enumerate(
        sorted(clusters_info, key=lambda x: len(x[0]), reverse=True), 1
    ):
        route, km_ruta = pickup_delivery_route(cluster_movs, dist)

        items_agg = cluster_movs.groupby("Item")["Cantidad"].sum()
        items_str = " | ".join(f"{item}: {qty}" for item, qty in items_agg.items())
        itinerario = build_itinerario(cluster_movs, route)

        rutas.append({
            "Ruta": f"R{ruta_num:02d}",
            "Paradas_Ordenadas": " → ".join(route),
            "Cant_Paradas": len(route),
            "Items_Transportados": items_str,
            "Km_Ruta": km_ruta,
            "Criterio": criterio_principal,
            "_movimientos": cluster_movs.reset_index(drop=True),
            "_itinerario": itinerario,
        })

    return pd.DataFrame(rutas).sort_values("Km_Ruta").reset_index(drop=True)


# ─────────────────────────────────────────────
# PLANIFICADOR PRINCIPAL
# ─────────────────────────────────────────────

def planificar(balance_df, dist, dia_inicio, cap_camion=0, real_stock_df=None,
               umbral_km=10, max_paradas=8):
    balance = normalizar_balance(balance_df)

    if real_stock_df is not None and not real_stock_df.empty:
        balance = apply_real_stock(balance, real_stock_df, dia_inicio)

    items = sorted(balance["Item"].unique().tolist())
    start_idx = DIAS.index(dia_inicio)
    active_days = DIAS[start_idx:]

    movimientos_dia = {}
    rutas_dia = {}
    imposibles_total = []
    resumen_por_dia = []
    km_total = 0.0
    mov_total = 0

    for pos, day in enumerate(active_days):
        lista = []
        for item in items:
            mov_hoy, imp_hoy = cover_current_day(balance, item, active_days, pos, dist, cap_camion)
            mov_ant          = anticipate_week(balance, item, active_days, pos, dist, cap_camion)
            lista.extend(mov_hoy + mov_ant)
            imposibles_total.extend(imp_hoy)

        cols = ["Item", "Origen", "Destino", "Cantidad", "Km", "Motivo"]
        df_day = pd.DataFrame(lista, columns=cols) if lista else pd.DataFrame(columns=cols)
        df_day = consolidar_movimientos(df_day)
        movimientos_dia[day] = df_day

        # Consolidar rutas del día
        rutas_dia[day] = consolidar_rutas(df_day, dist, umbral_km, max_paradas)

        km_dia = df_day["Km"].sum() if not df_day.empty else 0
        km_total += km_dia
        mov_total += len(df_day)

        superavit = sum(max(0, int(row[day])) for _, row in balance.iterrows())
        deficit   = sum(abs(int(row[day])) for _, row in balance.iterrows() if int(row[day]) < 0)

        resumen_por_dia.append({
            "Dia": day, "Movimientos": len(df_day),
            "Rutas_Consolidadas": len(rutas_dia[day]),
            "Km_Movimientos": round(km_dia, 2),
            "Km_Rutas": round(rutas_dia[day]["Km_Ruta"].sum(), 2) if not rutas_dia[day].empty else 0,
            "Superavit_remanente": superavit,
            "Deficit_remanente": deficit
        })

    resumen = pd.DataFrame({
        "Indicador": ["Día inicial", "Movimientos totales", "Km totales",
                      "Umbral consolidación", "Máx. paradas por ruta", "Estrategia"],
        "Valor": [
            dia_inicio, mov_total, round(km_total, 2), f"{umbral_km} km", max_paradas,
            "Secuencial + stock real + capacidad camión + consolidación + pickup-before-delivery"
        ]
    })

    df_imposibles = pd.DataFrame(imposibles_total) if imposibles_total else \
        pd.DataFrame(columns=["Item", "Salon", "Dia", "Deficit_total", "Cubierto", "No_cubierto", "Motivo"])

    return movimientos_dia, rutas_dia, resumen, pd.DataFrame(resumen_por_dia), \
           balance, active_days, df_imposibles


# ─────────────────────────────────────────────
# EXPORTAR EXCEL
# ─────────────────────────────────────────────

def generar_excel(movimientos_dia, rutas_dia, resumen, resumen_dia, balance_final, active_days, imposibles):
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        for dia in active_days:
            movimientos_dia.get(dia, pd.DataFrame()).to_excel(
                writer, sheet_name=f"Movimientos_{dia}", index=False)
            rutas = rutas_dia.get(dia, pd.DataFrame())
            if not rutas.empty:
                cols_exp = ["Ruta", "Paradas_Ordenadas", "Cant_Paradas",
                            "Items_Transportados", "Km_Ruta", "Criterio"]
                rutas[cols_exp].to_excel(writer, sheet_name=f"Rutas_{dia}", index=False)
                # Exportar itinerario detallado
                itin_rows = []
                for _, ruta in rutas.iterrows():
                    for parada_info in ruta["_itinerario"]:
                        parada = parada_info["parada"]
                        for accion in parada_info["cargar"]:
                            itin_rows.append({"Ruta": ruta["Ruta"], "Parada": parada,
                                              "Accion": "Cargar", "Detalle": accion})
                        for accion in parada_info["dejar"]:
                            itin_rows.append({"Ruta": ruta["Ruta"], "Parada": parada,
                                              "Accion": "Dejar", "Detalle": accion})
                if itin_rows:
                    pd.DataFrame(itin_rows).to_excel(
                        writer, sheet_name=f"Itinerario_{dia}", index=False)
        resumen.to_excel(writer, sheet_name="Resumen_Semanal", index=False)
        resumen_dia.to_excel(writer, sheet_name="Resumen_Por_Dia", index=False)
        balance_final.to_excel(writer, sheet_name="Balance_Final_Ajustado", index=False)
        if not imposibles.empty:
            imposibles.to_excel(writer, sheet_name="Deficit_No_Cubierto", index=False)
    return output.getvalue()


def fusionar_rutas_manual(df_rutas, indices_seleccionados, dist):
    """
    Fusiona las rutas en indices_seleccionados en una sola.
    Recalcula pickup-before-delivery e itinerario.
    """
    if len(indices_seleccionados) < 2:
        return df_rutas

    df_rutas = df_rutas.reset_index(drop=True)
    seleccionadas = df_rutas.iloc[indices_seleccionados]
    resto         = df_rutas.drop(index=indices_seleccionados).reset_index(drop=True)

    movs_unidas = pd.concat(
        [r["_movimientos"] for _, r in seleccionadas.iterrows()],
        ignore_index=True
    )

    route, km_ruta = pickup_delivery_route(movs_unidas, dist)
    items_agg = movs_unidas.groupby("Item")["Cantidad"].sum()
    items_str = " | ".join(f"{it}: {qty}" for it, qty in items_agg.items())
    itinerario = build_itinerario(movs_unidas, route)

    nueva_ruta = pd.DataFrame([{
        "Ruta":               seleccionadas.iloc[0]["Ruta"],
        "Paradas_Ordenadas":  " → ".join(route),
        "Cant_Paradas":       len(route),
        "Items_Transportados":items_str,
        "Km_Ruta":            km_ruta,
        "Criterio":           "Fusión manual",
        "_movimientos":       movs_unidas,
        "_itinerario":        itinerario,
    }])

    insert_pos    = min(indices_seleccionados)
    parte_antes   = resto.iloc[:insert_pos]
    parte_despues = resto.iloc[insert_pos:]
    df_nuevo = pd.concat([parte_antes, nueva_ruta, parte_despues], ignore_index=True)
    df_nuevo["Ruta"] = [f"R{i+1:02d}" for i in range(len(df_nuevo))]
    return df_nuevo.sort_values("Km_Ruta").reset_index(drop=True)


def generar_mapa_rutas(df_rutas, salones_df, dist, costo_km, costo_peaje, tarifa_hora, velocidad):
    """
    Genera un mapa Folium con todas las rutas del día.
    - Cada ruta tiene un color distinto
    - Líneas con flechas muestran la dirección del recorrido
    - Popups en cada parada con detalle de carga/descarga y costo
    - Leyenda con resumen por ruta
    """
    # Preparar lookup de coordenadas
    sal = salones_df.copy()
    sal.columns = [str(c).strip() for c in sal.columns]
    sal["Salon"] = sal["Salon"].astype(str).str.strip()
    sal["Latitud"]  = pd.to_numeric(sal["Latitud"],  errors="coerce")
    sal["Longitud"] = pd.to_numeric(sal["Longitud"], errors="coerce")
    coords = {row["Salon"]: (row["Latitud"], row["Longitud"]) for _, row in sal.iterrows()}

    # Centro del mapa: promedio de todas las coords válidas
    lats = [v[0] for v in coords.values() if pd.notna(v[0])]
    lons = [v[1] for v in coords.values() if pd.notna(v[1])]
    center = (sum(lats)/len(lats), sum(lons)/len(lons)) if lats else (-34.6, -58.4)

    mapa = folium.Map(location=center, zoom_start=11, tiles="CartoDB positron")

    # Paleta de colores para rutas
    COLORES = [
        "#e6194b","#3cb44b","#4363d8","#f58231","#911eb4",
        "#42d4f4","#f032e6","#bfef45","#fabed4","#469990",
        "#dcbeff","#9A6324","#fffac8","#800000","#aaffc3",
        "#808000","#ffd8b1","#000075","#a9a9a9","#000000",
    ]

    leyenda_html = """
    <div style="position:fixed;bottom:30px;left:30px;z-index:1000;
                background:white;padding:12px 16px;border-radius:8px;
                box-shadow:0 2px 8px rgba(0,0,0,0.3);font-family:sans-serif;
                font-size:13px;max-height:340px;overflow-y:auto;min-width:220px">
      <b style="font-size:14px">🚛 Rutas del día</b><br><br>
    """

    for r_idx, (_, ruta) in enumerate(df_rutas.iterrows()):
        color  = COLORES[r_idx % len(COLORES)]
        itiner = ruta["_itinerario"]
        paradas_ord = [p["parada"] for p in itiner]
        km_r   = ruta["Km_Ruta"]
        costo_r= calcular_costo_ruta(km_r, costo_km, costo_peaje, tarifa_hora, velocidad)
        ruta_id= ruta["Ruta"]
        es_manual = ruta.get("Criterio") == "Fusión manual"
        icono_ruta = "🔗" if es_manual else "🚛"

        # Leyenda entry
        leyenda_html += (
            f'<div style="margin-bottom:6px">'
            f'<span style="display:inline-block;width:14px;height:14px;'
            f'background:{color};border-radius:3px;margin-right:6px;vertical-align:middle"></span>'
            f'<b>{icono_ruta} {ruta_id}</b> · {km_r} km · ${costo_r:,.0f}'
            f'</div>'
        )

        # Dibujar líneas entre paradas consecutivas con flecha
        for i in range(len(paradas_ord) - 1):
            p_from = paradas_ord[i]
            p_to   = paradas_ord[i + 1]
            c_from = coords.get(p_from)
            c_to   = coords.get(p_to)
            if not c_from or not c_to:
                continue
            if any(pd.isna(x) for x in c_from + c_to):
                continue

            folium.PolyLine(
                locations=[c_from, c_to],
                color=color, weight=3.5, opacity=0.85,
                tooltip=f"{ruta_id}: {p_from} → {p_to}"
            ).add_to(mapa)

            # Flecha en el punto medio
            mid_lat = (c_from[0] + c_to[0]) / 2
            mid_lon = (c_from[1] + c_to[1]) / 2
            folium.RegularPolygonMarker(
                location=[mid_lat, mid_lon],
                number_of_sides=3,
                radius=6,
                color=color,
                fill=True,
                fill_color=color,
                fill_opacity=0.9,
                rotation=0,
                tooltip=f"{ruta_id}"
            ).add_to(mapa)

        # Marcadores por parada
        for orden, parada_info in enumerate(itiner):
            parada = parada_info["parada"]
            c = coords.get(parada)
            if not c or any(pd.isna(x) for x in c):
                continue

            cargar = parada_info.get("cargar", [])
            dejar  = parada_info.get("dejar", [])

            # Construir popup HTML
            acciones_html = ""
            for item in cargar:
                acciones_html += f"<div style='color:#1a7a1a'>✅ <b>Cargar:</b> {item}</div>"
            for item in dejar:
                acciones_html += f"<div style='color:#7a4000'>📦 <b>Dejar:</b> {item}</div>"

            popup_html = f"""
            <div style='font-family:sans-serif;font-size:13px;min-width:180px'>
              <b style='color:{color};font-size:14px'>{icono_ruta} {ruta_id}</b>
              <hr style='margin:4px 0'>
              <b>📍 {parada}</b><br>
              <span style='color:#888'>Parada {orden+1} de {len(itiner)}</span>
              <hr style='margin:4px 0'>
              {acciones_html if acciones_html else '<i style="color:#888">Solo paso</i>'}
            </div>"""

            # Número de orden dentro del marcador
            icon_html = f"""
            <div style='background:{color};color:white;border-radius:50%;
                        width:26px;height:26px;display:flex;align-items:center;
                        justify-content:center;font-weight:bold;font-size:12px;
                        border:2px solid white;box-shadow:0 1px 4px rgba(0,0,0,0.4)'>
              {orden+1}
            </div>"""

            folium.Marker(
                location=c,
                popup=folium.Popup(popup_html, max_width=260),
                tooltip=f"{ruta_id} · Parada {orden+1}: {parada}",
                icon=folium.DivIcon(html=icon_html, icon_size=(26, 26), icon_anchor=(13, 13))
            ).add_to(mapa)

    leyenda_html += "</div>"
    mapa.get_root().html.add_child(folium.Element(leyenda_html))

    return mapa


# ─────────────────────────────────────────────
# FUSIÓN MANUAL DE RUTAS
    """
    Fusiona las rutas en indices_seleccionados en una sola ruta.
    Recalcula el orden pickup-before-delivery y el itinerario.
    Devuelve el nuevo df_rutas con la fusión aplicada.
    """
    if len(indices_seleccionados) < 2:
        return df_rutas

    df_rutas = df_rutas.reset_index(drop=True)
    seleccionadas = df_rutas.iloc[indices_seleccionados]
    resto         = df_rutas.drop(index=indices_seleccionados).reset_index(drop=True)

    # Unir todos los movimientos
    movs_unidas = pd.concat(
        [r["_movimientos"] for _, r in seleccionadas.iterrows()],
        ignore_index=True
    )

    # Recalcular ruta con pickup-before-delivery
    route, km_ruta = pickup_delivery_route(movs_unidas, dist)

    items_agg = movs_unidas.groupby("Item")["Cantidad"].sum()
    items_str = " | ".join(f"{it}: {qty}" for it, qty in items_agg.items())
    itinerario = build_itinerario(movs_unidas, route)

    nueva_ruta = pd.DataFrame([{
        "Ruta":              seleccionadas.iloc[0]["Ruta"],   # conserva el primer ID
        "Paradas_Ordenadas": " → ".join(route),
        "Cant_Paradas":      len(route),
        "Items_Transportados": items_str,
        "Km_Ruta":           km_ruta,
        "Criterio":          "Fusión manual",
        "_movimientos":      movs_unidas,
        "_itinerario":       itinerario,
    }])

    # Reinsertar en la posición de la primera ruta seleccionada
    insert_pos = min(indices_seleccionados)
    parte_antes = resto.iloc[:insert_pos]
    parte_despues = resto.iloc[insert_pos:]

    df_nuevo = pd.concat([parte_antes, nueva_ruta, parte_despues], ignore_index=True)

    # Renumerar rutas
    df_nuevo["Ruta"] = [f"R{i+1:02d}" for i in range(len(df_nuevo))]

    return df_nuevo.sort_values("Km_Ruta").reset_index(drop=True)


def extraer_id_drive(url_o_id):
    """Extrae el file ID de una URL de Google Drive o lo devuelve directamente."""
    import re
    patrones = [
        r"/file/d/([a-zA-Z0-9_-]+)",
        r"id=([a-zA-Z0-9_-]+)",
        r"^([a-zA-Z0-9_-]{25,})$",
    ]
    url_o_id = url_o_id.strip()
    for patron in patrones:
        m = re.search(patron, url_o_id)
        if m:
            return m.group(1)
    return None


def descargar_desde_drive(file_id):
    """Descarga un archivo de Google Drive y devuelve BytesIO. Requiere acceso público."""
    url = f"https://drive.google.com/uc?id={file_id}"
    with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
        tmp_path = tmp.name
    try:
        gdown.download(url, tmp_path, quiet=True, fuzzy=True)
        with open(tmp_path, "rb") as f:
            data = f.read()
        Path(tmp_path).unlink(missing_ok=True)
        return BytesIO(data)
    except Exception as e:
        Path(tmp_path).unlink(missing_ok=True)
        raise e


# ─────────────────────────────────────────────
# INTERFAZ STREAMLIT
# ─────────────────────────────────────────────

col_logo, col_title = st.columns([1, 8])
with col_title:
    st.markdown("## 🚛 TMS JANOS — Optimizador de Logística")
    st.caption("v14 · Consolidación de rutas eficientes por zona, origen y destino")

st.divider()

# ── SIDEBAR ──────────────────────────────────
with st.sidebar:
    st.header("⚙️ Configuración")

    st.subheader("📂 Fuente de datos")
    fuente = st.radio("Origen del archivo", ["💻 Subir desde mi PC", "☁️ Google Drive"], horizontal=True)

    archivo = None
    if fuente == "💻 Subir desde mi PC":
        archivo = st.file_uploader("Seleccioná el archivo Excel", type=["xlsx"], label_visibility="collapsed")
    else:
        drive_url = st.text_input(
            "Link o ID del archivo en Drive",
            placeholder="https://drive.google.com/file/d/... o solo el ID",
            help=(
                "El archivo debe ser accesible: en Drive hacé click derecho → "
                "Compartir → 'Cualquier persona con el enlace puede ver'."
            )
        )
        if drive_url:
            file_id = extraer_id_drive(drive_url)
            if not file_id:
                st.error("No pude extraer el ID del link. Verificá que sea un link de Google Drive válido.")
            else:
                if st.button("⬇️ Descargar desde Drive", type="primary"):
                    with st.spinner("Descargando desde Google Drive..."):
                        try:
                            archivo = descargar_desde_drive(file_id)
                            st.session_state["archivo_drive"] = archivo
                            st.success("✅ Archivo descargado correctamente.")
                        except Exception as e:
                            st.error(f"❌ Error al descargar: {e}\n\nVerificá que el archivo sea público.")
                elif "archivo_drive" in st.session_state:
                    archivo = st.session_state["archivo_drive"]
                    st.caption("✅ Usando archivo descargado de Drive.")

    st.subheader("📅 Día de inicio")
    dia_auto = detect_current_day()
    usar_dia_manual = st.toggle("Forzar día manualmente", value=False)
    if usar_dia_manual:
        dia_inicio = st.selectbox("Seleccioná el día", DIAS, index=DIAS.index(dia_auto))
    else:
        dia_inicio = dia_auto
        st.info(f"Día detectado: **{dia_auto}**")

    st.subheader("🚚 Capacidad del camión")
    cap_camion = st.number_input(
        "Unidades máximas por viaje (0 = sin límite)",
        min_value=0, value=0, step=1
    )

    st.subheader("🗺️ Consolidación de rutas")
    umbral_km = st.slider(
        "Umbral de distancia para consolidar (km)",
        min_value=1, max_value=50, value=10, step=1,
        help=(
            "Dos movimientos se consolidan si:\n"
            "1. Mismo origen + destinos a ≤ N km\n"
            "2. Mismo destino + orígenes a ≤ N km\n"
            "3. Todos sus puntos dentro de N km"
        )
    )
    max_paradas = st.slider(
        "Máx. paradas por ruta",
        min_value=2, max_value=20, value=8, step=1,
        help="Límite de paradas por viaje. Rutas que superen este límite no se fusionan entre sí."
    )

    st.subheader("💰 Parámetros de costo")
    costo_km = st.number_input(
        "Costo por km (ARS)", min_value=0, value=500, step=50,
        help="Combustible + depreciación del vehículo por km recorrido"
    )
    costo_peaje = st.number_input(
        "Peaje promedio por salida (ARS)", min_value=0, value=0, step=100,
        help="Costo fijo de peaje por viaje (promedio)"
    )
    tarifa_hora = st.number_input(
        "Tarifa hora chofer (ARS)", min_value=0, value=3000, step=500,
        help="Costo por hora de trabajo del chofer"
    )
    velocidad = st.number_input(
        "Velocidad promedio (km/h)", min_value=10, value=40, step=5,
        help="Se usa para estimar horas de trabajo por ruta"
    )

    st.divider()
    st.caption("TMS JANOS v14 · Logística de salones")

# ── MAIN ─────────────────────────────────────

if not archivo:
    st.info("👈 Subí tu archivo Excel desde el panel lateral para comenzar.")
    st.markdown("""
    **El archivo debe tener estas hojas:**
    - `Salones` — con columnas: `Salon`, `Latitud`, `Longitud`
    - `Balance_Diario_Control` — con columnas: `Salon`, `Item`, `Lunes` … `Domingo`
    """)
    st.stop()

xls    = pd.ExcelFile(archivo)
errors = validate_excel(xls)

if errors:
    st.error("**❌ El archivo tiene errores:**")
    for e in errors:
        st.markdown(f"- {e}")
    st.stop()

salones_df   = xls.parse("Salones")
balance_df   = xls.parse("Balance_Diario_Control")
balance_norm = normalizar_balance(balance_df)
items_list   = sorted(balance_norm["Item"].unique())
salones_list = sorted(balance_norm["Salon"].unique())

st.success(f"✅ Archivo válido — **{len(salones_list)} salones**, **{len(items_list)} ítems**")

# ── CORRECCIÓN DE STOCK REAL ──────────────────
with st.expander("📦 Corrección de stock real para hoy (opcional)", expanded=False):
    st.caption(
        "Si el stock real difiere de la proyección, ingresalo acá. "
        "El delta se propaga a todos los días futuros."
    )
    template_rows = [
        {"Salon": s, "Item": it, "Stock_Real": 0}
        for it in items_list for s in salones_list
    ]
    real_stock_edited = st.data_editor(
        pd.DataFrame(template_rows),
        use_container_width=True,
        num_rows="fixed",
        column_config={
            "Salon":      st.column_config.TextColumn("Salón", disabled=True),
            "Item":       st.column_config.TextColumn("Ítem", disabled=True),
            "Stock_Real": st.column_config.NumberColumn("Stock Real Hoy", min_value=0, step=1),
        }
    )
    real_stock_df = real_stock_edited[real_stock_edited["Stock_Real"] != 0].copy()
    if not real_stock_df.empty:
        st.info(f"Se aplicarán correcciones en **{len(real_stock_df)} filas**.")

# ── BOTÓN EJECUTAR ────────────────────────────
st.divider()
run = st.button("🚀 Ejecutar optimización", type="primary", use_container_width=True)

if run:
    rs_df = real_stock_df if not real_stock_df.empty else None

    with st.spinner("⏳ Calculando distancias, optimizando y consolidando rutas..."):
        dist = calcular_distancias(salones_df)
        movimientos_dia, rutas_dia, resumen, resumen_dia, balance_final, active_days, imposibles = planificar(
            balance_df, dist, dia_inicio, cap_camion, rs_df, umbral_km, max_paradas
        )
        # Agregar costos a cada día
        for d in active_days:
            movimientos_dia[d] = agregar_costos_a_movimientos(
                movimientos_dia[d], rutas_dia[d], costo_km, costo_peaje, tarifa_hora, velocidad
            )

    # Guardar en historial
    registro = construir_registro(
        dia_inicio, active_days, movimientos_dia, rutas_dia,
        imposibles, costo_km, costo_peaje, tarifa_hora, velocidad
    )
    guardar_ejecucion(registro)

    st.session_state.update({
        "rutas_dia":       rutas_dia,
        "movimientos_dia": movimientos_dia,
        "active_days":     active_days,
        "dist":            dist,
        "imposibles":      imposibles,
        "resumen":         resumen,
        "resumen_dia":     resumen_dia,
        "balance_final":   balance_final,
        "resultado_listo": True,
    })
    st.success("✅ Optimización completada")

# ── MOSTRAR RESULTADOS (desde session_state) ──
if st.session_state.get("resultado_listo"):
    rutas_dia       = st.session_state["rutas_dia"]
    movimientos_dia = st.session_state["movimientos_dia"]
    active_days     = st.session_state["active_days"]
    dist            = st.session_state["dist"]
    imposibles      = st.session_state.get("imposibles", pd.DataFrame())
    resumen         = st.session_state.get("resumen", pd.DataFrame())
    resumen_dia     = st.session_state.get("resumen_dia", pd.DataFrame())
    balance_final   = st.session_state.get("balance_final", pd.DataFrame())

    # ── MÉTRICAS GLOBALES ─────────────────────
    total_mov    = sum(len(movimientos_dia[d]) for d in active_days)
    total_km     = sum(movimientos_dia[d]["Km"].sum() for d in active_days if not movimientos_dia[d].empty)
    total_rutas  = sum(len(rutas_dia[d]) for d in active_days)
    total_costo  = sum(
        movimientos_dia[d]["Costo_ARS"].sum() for d in active_days
        if not movimientos_dia[d].empty and "Costo_ARS" in movimientos_dia[d].columns
    )
    n_imp = len(imposibles)

    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("📦 Movimientos", total_mov)
    c2.metric("🗺️ Rutas", total_rutas)
    c3.metric("🛣️ Km totales", f"{total_km:.1f}")
    c4.metric("💰 Costo semana", f"${total_costo:,.0f}")
    c5.metric("📅 Días", len(active_days))
    c6.metric("⚠️ Imposibles", n_imp,
              delta="OK" if n_imp == 0 else f"-{n_imp}",
              delta_color="normal" if n_imp == 0 else "inverse")

    st.divider()

    # ── TABS ──────────────────────────────────
    tab_labels = (
        [f"📅 {d}" for d in active_days]
        + ["📊 Resumen", "⚠️ Imposibles", "🗂️ Balance Final", "📈 Dashboard Estratégico"]
    )
    tabs = st.tabs(tab_labels)

    for i, day in enumerate(active_days):
        with tabs[i]:
            df_mov   = movimientos_dia.get(day, pd.DataFrame())
            df_rutas = rutas_dia.get(day, pd.DataFrame())

            if df_mov.empty:
                st.info(f"Sin movimientos el {day}.")
                continue

            costo_dia = df_mov["Costo_ARS"].sum() if "Costo_ARS" in df_mov.columns else 0

            sub1, sub2, sub3 = st.tabs(["🗺️ Rutas consolidadas", "🗺️ Mapa", "📋 Movimientos detalle"])

            with sub1:
                if df_rutas.empty:
                    st.info("Sin rutas consolidadas.")
                else:
                    km_rutas = df_rutas["Km_Ruta"].sum()
                    r1, r2, r3, r4 = st.columns(4)
                    r1.metric("Viajes del día", len(df_rutas))
                    r2.metric("Km de ruta total", f"{km_rutas:.1f} km")
                    r3.metric("Movimientos agrupados", len(df_mov))
                    r4.metric("💰 Costo del día", f"${costo_dia:,.0f}")

                    # ── FUSIÓN MANUAL ─────────────────────────
                    st.markdown("---")
                    st.markdown("#### ✂️ Fusión manual de rutas")
                    st.caption("Tildá las rutas que querés unificar y presioná el botón.")

                    seleccion_key = f"sel_{day}"
                    if seleccion_key not in st.session_state:
                        st.session_state[seleccion_key] = []

                    checks = {}
                    for idx, ruta in df_rutas.iterrows():
                        km_r    = ruta["Km_Ruta"]
                        costo_r = calcular_costo_ruta(km_r, costo_km, costo_peaje, tarifa_hora, velocidad)
                        label   = f"**{ruta['Ruta']}** — {ruta['Paradas_Ordenadas']} · {km_r} km · ${costo_r:,.0f}"
                        checks[idx] = st.checkbox(label, key=f"chk_{day}_{idx}")

                    indices_sel = [idx for idx, marcado in checks.items() if marcado]

                    col_btn1, col_btn2 = st.columns([2, 1])
                    with col_btn1:
                        fusionar = st.button(
                            f"🔗 Fusionar {len(indices_sel)} rutas seleccionadas",
                            key=f"btn_fusionar_{day}",
                            disabled=len(indices_sel) < 2,
                            type="primary",
                        )
                    with col_btn2:
                        if st.button("↩️ Deshacer última fusión", key=f"btn_undo_{day}",
                                     disabled=f"rutas_dia_backup_{day}" not in st.session_state):
                            st.session_state["rutas_dia"][day] = st.session_state[f"rutas_dia_backup_{day}"]
                            del st.session_state[f"rutas_dia_backup_{day}"]
                            st.rerun()

                    if fusionar and len(indices_sel) >= 2:
                        # Guardar backup para deshacer
                        st.session_state[f"rutas_dia_backup_{day}"] = df_rutas.copy()
                        nueva_df_rutas = fusionar_rutas_manual(df_rutas, indices_sel, dist)
                        st.session_state["rutas_dia"][day] = nueva_df_rutas
                        st.success(f"✅ {len(indices_sel)} rutas fusionadas en una sola.")
                        st.rerun()

                    # ── DETALLE DE RUTAS ──────────────────────
                    st.markdown("---")
                    for r_idx, ruta in df_rutas.iterrows():
                        km_r    = ruta["Km_Ruta"]
                        costo_r = calcular_costo_ruta(km_r, costo_km, costo_peaje, tarifa_hora, velocidad)
                        es_manual = ruta.get("Criterio") in ("Fusión manual", "Orden manual")
                        prefix  = "🔗 " if es_manual else "🚛 "
                        with st.expander(
                            f"{prefix}{ruta['Ruta']} — {ruta['Paradas_Ordenadas']} · "
                            f"{km_r} km · ${costo_r:,.0f}",
                            expanded=False
                        ):
                            col_a, col_b, col_c, col_d = st.columns(4)
                            col_a.metric("Paradas", ruta["Cant_Paradas"])
                            col_b.metric("Km", f"{km_r} km")
                            col_c.metric("💰 Costo", f"${costo_r:,.0f}")
                            col_d.metric("Criterio", ruta["Criterio"])

                            # ── EDITOR DE ORDEN DE PARADAS ────────
                            st.markdown("#### ✏️ Editar orden de paradas")
                            ruta_id_key = ruta["Ruta"]
                            orden_key = f"orden_{day}_{ruta_id_key}"
                            # Siempre derivar de Paradas_Ordenadas — fuente de verdad
                            paradas_actuales = [
                                p.strip() for p in ruta["Paradas_Ordenadas"].split("→")
                                if p.strip()
                            ]
                            # Resetear si: no existe, distinto largo, o distintas paradas
                            estado_actual = st.session_state.get(orden_key, [])
                            if (len(estado_actual) != len(paradas_actuales) or
                                    set(estado_actual) != set(paradas_actuales)):
                                st.session_state[orden_key] = paradas_actuales.copy()

                            orden = st.session_state[orden_key]

                            # Mostrar paradas con botones ↑ ↓
                            for p_i, parada in enumerate(orden):
                                c1, c2, c3 = st.columns([6, 1, 1])
                                c1.markdown(f"**{p_i+1}.** 📍 {parada}")
                                if p_i > 0:
                                    if c2.button("↑", key=f"up_{day}_{ruta_id_key}_{p_i}"):
                                        orden[p_i-1], orden[p_i] = orden[p_i], orden[p_i-1]
                                        st.session_state[orden_key] = orden
                                        st.rerun()
                                if p_i < len(orden) - 1:
                                    if c3.button("↓", key=f"dn_{day}_{ruta_id_key}_{p_i}"):
                                        orden[p_i], orden[p_i+1] = orden[p_i+1], orden[p_i]
                                        st.session_state[orden_key] = orden
                                        st.rerun()

                            ba, bb = st.columns(2)
                            if ba.button("✅ Aplicar nuevo orden", key=f"aplicar_{day}_{ruta_id_key}", type="primary"):
                                st.session_state[f"rutas_dia_backup_{day}"] = \
                                    st.session_state["rutas_dia"][day].copy()

                                nuevo_km = sum(
                                    dist.get((orden[k], orden[k+1]), 0)
                                    for k in range(len(orden)-1)
                                )
                                nuevo_itin = build_itinerario(ruta["_movimientos"], orden)
                                items_agg = ruta["_movimientos"].groupby("Item")["Cantidad"].sum()
                                items_str = " | ".join(f"{it}: {qty}" for it, qty in items_agg.items())

                                df_mod = st.session_state["rutas_dia"][day].copy()
                                df_mod.at[r_idx, "Paradas_Ordenadas"] = " → ".join(orden)
                                df_mod.at[r_idx, "Km_Ruta"]           = round(nuevo_km, 2)
                                df_mod.at[r_idx, "Items_Transportados"]= items_str
                                df_mod.at[r_idx, "Criterio"]           = "Orden manual"
                                df_mod.at[r_idx, "_itinerario"]        = nuevo_itin
                                st.session_state["rutas_dia"][day] = df_mod
                                del st.session_state[orden_key]
                                st.success("✅ Orden aplicado.")
                                st.rerun()

                            if bb.button("↩️ Restablecer orden original", key=f"reset_{day}_{ruta_id_key}"):
                                st.session_state[orden_key] = paradas_actuales.copy()
                                st.rerun()

                            st.markdown("---")

                            # ── ITINERARIO ────────────────────────
                            st.markdown("#### 🗺️ Itinerario")
                            for parada_info in ruta["_itinerario"]:
                                lineas = [f"**📍 {parada_info['parada']}**"]
                                for it in parada_info["cargar"]:
                                    lineas.append(f"&nbsp;&nbsp;&nbsp;✅ **Cargar:** {it}")
                                for it in parada_info["dejar"]:
                                    lineas.append(f"&nbsp;&nbsp;&nbsp;📦 **Dejar:** {it}")
                                st.markdown("  \n".join(lineas), unsafe_allow_html=True)
                                st.markdown("---")

                            st.markdown("#### 📋 Movimientos de esta ruta")
                            movs_ruta = ruta["_movimientos"]
                            cols_show = [c for c in ["Item", "Origen", "Destino", "Cantidad", "Km", "Motivo"]
                                         if c in movs_ruta.columns]
                            st.dataframe(movs_ruta[cols_show], use_container_width=True, hide_index=True)

                    st.markdown("---")
                    cols_tabla = ["Ruta", "Paradas_Ordenadas", "Cant_Paradas",
                                  "Items_Transportados", "Km_Ruta", "Criterio"]
                    st.dataframe(df_rutas[cols_tabla], use_container_width=True, hide_index=True)

            with sub2:
                st.caption("Cada color representa una ruta. Hacé click en un marcador para ver el detalle de la parada.")
                if df_rutas.empty:
                    st.info("Sin rutas para mostrar en el mapa.")
                else:
                    mapa = generar_mapa_rutas(
                        df_rutas, salones_df, dist,
                        costo_km, costo_peaje, tarifa_hora, velocidad
                    )
                    st_folium(mapa, use_container_width=True, height=580, returned_objects=[])

            with sub3:
                cols_show = [c for c in ["Item","Origen","Destino","Cantidad","Km","Costo_ARS","Motivo"]
                             if c in df_mov.columns]
                st.markdown(f"**{len(df_mov)} movimientos — {df_mov['Km'].sum():.1f} km — ${costo_dia:,.0f}**")
                st.dataframe(df_mov[cols_show], use_container_width=True, hide_index=True)

    # ── TAB RESUMEN ───────────────────────────
    with tabs[-4]:
        # Costo por día
        costo_rows = []
        for d in active_days:
            df = movimientos_dia.get(d, pd.DataFrame())
            costo_d = df["Costo_ARS"].sum() if not df.empty and "Costo_ARS" in df.columns else 0
            km_d    = df["Km"].sum() if not df.empty else 0
            costo_rows.append({"Día": d, "Movimientos": len(df), "Km": round(km_d,1),
                                "Costo_ARS": round(costo_d, 0)})
        df_costos = pd.DataFrame(costo_rows)
        st.markdown("### 💰 Costos por día")
        st.dataframe(df_costos, use_container_width=True, hide_index=True)
        st.bar_chart(df_costos.set_index("Día")["Costo_ARS"])

        # Costo por ítem
        st.markdown("### 📦 Costo por ítem (semana)")
        costo_item_rows = []
        for d in active_days:
            df = movimientos_dia.get(d, pd.DataFrame())
            if df.empty or "Costo_ARS" not in df.columns:
                continue
            for item, grp in df.groupby("Item"):
                costo_item_rows.append({"Item": item, "Costo_ARS": grp["Costo_ARS"].sum(),
                                        "Km": grp["Km"].sum(), "Movimientos": len(grp)})
        if costo_item_rows:
            df_ci = pd.DataFrame(costo_item_rows).groupby("Item", as_index=False).sum()
            df_ci["Costo_ARS"] = df_ci["Costo_ARS"].round(0)
            df_ci["Km"] = df_ci["Km"].round(1)
            st.dataframe(df_ci, use_container_width=True, hide_index=True)

        st.markdown("---")
        st.dataframe(resumen_dia, use_container_width=True, hide_index=True)
        st.dataframe(resumen, use_container_width=True, hide_index=True)

    # ── TAB IMPOSIBLES ────────────────────────
    with tabs[-3]:
        if imposibles.empty:
            st.success("✅ Todos los déficits fueron cubiertos.")
        else:
            st.warning(f"⚠️ **{len(imposibles)} movimientos no cubiertos** por falta de stock.")
            st.dataframe(imposibles, use_container_width=True, hide_index=True)

    # ── TAB BALANCE FINAL ─────────────────────
    with tabs[-2]:
        st.caption("Balance proyectado después de todos los movimientos.")
        st.dataframe(balance_final, use_container_width=True, hide_index=True)

    # ── TAB DASHBOARD ESTRATÉGICO ─────────────
    with tabs[-1]:
        st.markdown("## 📈 Dashboard Estratégico")

        historial = cargar_historial()
        df_hist   = historial_a_dataframe(historial)

        # ── Evolución de costos ───────────────
        st.markdown("### 💰 Evolución de costos logísticos")
        if df_hist.empty or len(df_hist) < 2:
            st.info("Ejecutá el sistema al menos 2 veces para ver la evolución histórica.")
        else:
            # Agrupado por semana y por mes
            df_hist["Semana"] = df_hist["Fecha"].dt.to_period("W").astype(str)
            df_hist["Mes"]    = df_hist["Fecha"].dt.to_period("M").astype(str)

            col_t1, col_t2 = st.columns(2)
            with col_t1:
                st.markdown("**Por ejecución**")
                st.line_chart(df_hist.set_index("Fecha")["Costo_ARS"])
            with col_t2:
                st.markdown("**Por mes**")
                df_mes = df_hist.groupby("Mes")["Costo_ARS"].sum().reset_index()
                st.bar_chart(df_mes.set_index("Mes")["Costo_ARS"])

            # Comparativa con ejecución anterior
            if len(df_hist) >= 2:
                ultimo  = df_hist.iloc[-1]
                anterior= df_hist.iloc[-2]
                delta   = ultimo["Costo_ARS"] - anterior["Costo_ARS"]
                st.markdown("---")
                h1, h2, h3, h4 = st.columns(4)
                h1.metric("Costo última ejecución", f"${ultimo['Costo_ARS']:,.0f}",
                           delta=f"${delta:+,.0f} vs anterior",
                           delta_color="inverse")
                h2.metric("Km última ejecución", f"{ultimo['Km']:.1f} km")
                h3.metric("Movimientos últ. ejec.", int(ultimo["Movimientos"]))
                h4.metric("Total ejecuciones", len(df_hist))

            # Tabla historial completo
            with st.expander("📋 Ver historial completo", expanded=False):
                df_show = df_hist.copy()
                df_show["Fecha"] = df_show["Fecha"].dt.strftime("%Y-%m-%d")
                df_show["Costo_ARS"] = df_show["Costo_ARS"].apply(lambda x: f"${x:,.0f}")
                st.dataframe(df_show, use_container_width=True, hide_index=True)

        st.divider()

        # ── Recomendaciones de hubs ───────────
        st.markdown("### 🏢 Hubs de distribución recomendados")
        st.caption("Salones con superávit consistente que, usados como puntos de consolidación, reducirían km y costos.")
        with st.spinner("Analizando hubs potenciales..."):
            hubs = analizar_hubs_potenciales(balance_df, dist, costo_km, tarifa_hora, velocidad)

        if not hubs:
            st.info("No se detectaron hubs potenciales con los datos actuales.")
        else:
            for h in hubs:
                with st.container():
                    st.markdown(f"""
<div style="background:#f0f7ff;border-left:4px solid #1f77b4;border-radius:6px;
            padding:0.8rem 1rem;margin-bottom:0.6rem;">
  <b>🏢 {h['Salon']}</b> — {h['Items_superavit']} ítems con superávit · {h['Salones_zona']} salones en zona<br>
  <span style="color:#1f77b4;font-size:1.05rem;">{h['Recomendacion']}</span>
</div>""", unsafe_allow_html=True)

            df_hubs = pd.DataFrame([{
                "Salón hub":       h["Salon"],
                "Salones zona":    h["Salones_zona"],
                "Ahorro km/sem":   h["Ahorro_km_semana"],
                "Ahorro ARS/mes":  f"${h['Ahorro_ARS_mes']:,.0f}",
            } for h in hubs])
            st.dataframe(df_hubs, use_container_width=True, hide_index=True)

        st.divider()

        # ── Recomendaciones de compras ────────
        st.markdown("### 🛒 Compras de stock recomendadas")
        st.caption("Ítems con déficits imposibles recurrentes donde comprar stock adicional genera ahorro logístico.")
        compras = analizar_compras_recomendadas(balance_df, imposibles, costo_km, tarifa_hora, velocidad)

        if not compras:
            st.success("✅ Sin déficits imposibles — no se necesitan compras de emergencia.")
        else:
            for c in compras:
                with st.container():
                    st.markdown(f"""
<div style="background:#fff7e6;border-left:4px solid #ff7f0e;border-radius:6px;
            padding:0.8rem 1rem;margin-bottom:0.6rem;">
  <b>📦 {c['Item']}</b> — {c['Movimientos_imposibles']} movimientos sin cubrir<br>
  <span style="color:#d65f00;font-size:1.05rem;">{c['Recomendacion']}</span><br>
  <small>Días críticos: {c['Dias_criticos']}</small>
</div>""", unsafe_allow_html=True)

            df_compras = pd.DataFrame([{
                "Ítem":             c["Item"],
                "Unidades faltantes": c["Unidades_faltantes"],
                "Mov. imposibles":  c["Movimientos_imposibles"],
                "Días críticos":    c["Dias_criticos"],
                "Ahorro logístico": f"${c['Ahorro_logistica_ARS']:,.0f}",
            } for c in compras])
            st.dataframe(df_compras, use_container_width=True, hide_index=True)

    # ── DESCARGA ──────────────────────────────
    st.divider()
    excel_bytes = generar_excel(
        movimientos_dia, rutas_dia, resumen, resumen_dia, balance_final, active_days, imposibles
    )
    st.download_button(
        label="⬇️ Descargar resultado Excel",
        data=excel_bytes,
        file_name=f"resultado_tms_janos_v14_{dia_inicio}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True,
    )
