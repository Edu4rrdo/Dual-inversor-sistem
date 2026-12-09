import base64
import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import threading
import time
import urllib.request
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

import psycopg2
from psycopg2.extras import RealDictCursor
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from cfe_tarifa import (
    DEFAULT_CONSUMO_RED_DIARIO_KWH,
    calcular_ahorro_solar_lapso,
    ensure_tarifas_table,
    es_temporada_verano,
    obtener_tarifa_vigente,
)

# ==========================================
# CONFIGURACIÓN DESDE VARIABLES DE ENTORNO
# ==========================================
DB_HOST = os.getenv("DB_HOST", "postgres")
DB_PORT = int(os.getenv("DB_PORT", "5432"))
DB_NAME = os.getenv("POSTGRES_DB", "solar_db")
DB_USER = os.getenv("POSTGRES_USER", "solar_user")
DB_PASS = os.getenv("POSTGRES_PASSWORD", "")

WEB_SECRET_KEY = os.getenv("WEB_SECRET_KEY", "").strip()
if not WEB_SECRET_KEY:
    raise RuntimeError("WEB_SECRET_KEY es obligatorio en las variables de entorno.")

WEB_ADMIN_USER = os.getenv("WEB_ADMIN_USER", "admin").strip().lower()
WEB_ADMIN_PASS = os.getenv("WEB_ADMIN_PASS", "").strip()
DEFAULT_TARIFA_MXN = os.getenv("WEB_TARIFA_MXN_KWH", "3.50").strip()

SESSION_COOKIE_NAME = "solar_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600  # 7 días
PBKDF2_ITERATIONS = 310_000
CO2_KG_PER_KWH = 0.438  # Factor de emisión promedio red eléctrica México
AC_1T_KW = 0.65
AC_1_5T_KW = 0.95
AC_2T_KW = 1.25
AC_BOTH_KW = 2.20

SOLAR_LAT = 19.15
SOLAR_LON = -96.12
SOLAR_PEAK_KW = 6.6
SOLAR_TILT_DEG = 18
SOLAR_AZIMUTH_DEG = 0
SOLAR_PR = 0.80
SOLAR_TEMP_COEFF = -0.0035
SOLAR_FIXED_LOSS = 0.90
MIN_VALID_DAILY_KWH = 2.0
SOILING_ALERT_DROP_PCT = 12.0

# Rate limit anti-fuerza bruta en memoria: {ip: [timestamps_de_fallos]}
LOGIN_FAILURES: Dict[str, List[float]] = {}
MAX_LOGIN_ATTEMPTS = 8
LOGIN_WINDOW_SECONDS = 600  # 10 minutos

USERNAME_RE = re.compile(r"^[a-z0-9._-]{3,32}$")

WEATHER_URL = (
    f"https://api.open-meteo.com/v1/forecast"
    f"?latitude={SOLAR_LAT}&longitude={SOLAR_LON}"
    "&current=temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,uv_index,cloud_cover"
    "&hourly=temperature_2m,wind_speed_10m,global_tilted_irradiance,shortwave_radiation,cloud_cover"
    "&daily=temperature_2m_max,temperature_2m_min,apparent_temperature_max,uv_index_max,weather_code,shortwave_radiation_sum,sunshine_duration"
    f"&timezone=America%2FMexico_City&tilt={SOLAR_TILT_DEG}&azimuth={SOLAR_AZIMUTH_DEG}&past_days=7&forecast_days=7"
)
WEATHER_CACHE: Dict[str, object] = {"ts": 0.0, "data": None}
WEATHER_CACHE_TTL = 1200  # 20 minutos

WMO_WEATHER_MAP = {
    0: ("Despejado", "☀️"),
    1: ("Mayormente despejado", "🌤️"),
    2: ("Parcialmente nublado", "⛅"),
    3: ("Nublado", "☁️"),
    45: ("Neblina", "🌫️"),
    48: ("Niebla", "🌫️"),
    51: ("Llovizna ligera", "🌦️"),
    53: ("Llovizna", "🌦️"),
    55: ("Llovizna intensa", "🌧️"),
    61: ("Lluvia ligera", "🌧️"),
    63: ("Lluvia moderada", "🌧️"),
    65: ("Lluvia fuerte", "⛈️"),
    80: ("Chubascos", "🌦️"),
    81: ("Chubascos moderados", "🌧️"),
    82: ("Chubascos fuertes", "⛈️"),
    95: ("Tormenta eléctrica", "⛈️"),
    96: ("Tormenta con granizo", "⛈️"),
    99: ("Tormenta intensa", "⛈️"),
}


def clasificar_uv(uv: float) -> tuple[str, str]:
    if uv < 3.0:
        return ("Bajo", "low")
    if uv < 6.0:
        return ("Moderado", "moderate")
    if uv < 8.0:
        return ("Alto", "high")
    if uv < 11.0:
        return ("Muy alto", "very-high")
    return ("Extremo", "extreme")


def obtener_clima_boca_del_rio() -> Optional[dict]:
    ahora = time.time()
    if WEATHER_CACHE["data"] is not None and (ahora - float(WEATHER_CACHE["ts"])) < WEATHER_CACHE_TTL:
        return WEATHER_CACHE["data"]  # type: ignore[return-value]
    try:
        req = urllib.request.Request(WEATHER_URL, headers={"User-Agent": "SolarWebMonitor/1.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        cur = raw.get("current", {})
        daily = raw.get("daily", {})
        hourly = raw.get("hourly", {})

        hoy_iso = (datetime.utcnow() - timedelta(hours=6)).date().isoformat()
        daily_times = daily.get("time") or []
        daily_codes = daily.get("weather_code") or []
        daily_rads = daily.get("shortwave_radiation_sum") or []
        daily_sun = daily.get("sunshine_duration") or []
        daily_tmax = daily.get("temperature_2m_max") or []
        daily_tmin = daily.get("temperature_2m_min") or []
        daily_smax = daily.get("apparent_temperature_max") or []
        daily_uvmax = daily.get("uv_index_max") or []

        if hoy_iso in daily_times:
            today_idx = daily_times.index(hoy_iso)
        elif len(daily_times) > 7:
            today_idx = 7
        else:
            today_idx = 0

        def _build_day(idx: int) -> dict:
            d_code = int((daily_codes[idx] if idx < len(daily_codes) else 0) or 0)
            d_desc, d_emoji = WMO_WEATHER_MAP.get(d_code, ("Variable", "🌤️"))
            d_uv = round(float((daily_uvmax[idx] if idx < len(daily_uvmax) else 0.0) or 0.0), 1)
            d_uv_lbl, d_uv_cls = clasificar_uv(d_uv)
            d_rad = round(float((daily_rads[idx] if idx < len(daily_rads) else 0.0) or 0.0), 2)
            d_sun_h = round(float((daily_sun[idx] if idx < len(daily_sun) else 0.0) or 0.0) / 3600.0, 1)
            d_hsp = round(d_rad / 3.6, 2)
            d_est_kwh = round(SOLAR_PEAK_KW * d_hsp * SOLAR_PR, 1)
            return {
                "fecha": str(daily_times[idx]),
                "temp_max": round(float((daily_tmax[idx] if idx < len(daily_tmax) else 0.0) or 0.0), 1),
                "temp_min": round(float((daily_tmin[idx] if idx < len(daily_tmin) else 0.0) or 0.0), 1),
                "sensacion_max": round(float((daily_smax[idx] if idx < len(daily_smax) else 0.0) or 0.0), 1),
                "uv_max": d_uv,
                "uv_nivel_max": d_uv_lbl,
                "uv_clase_max": d_uv_cls,
                "rad_mj": d_rad,
                "sunshine_h": d_sun_h,
                "hsp": d_hsp,
                "estimated_kwh": d_est_kwh,
                "descripcion": d_desc,
                "emoji": d_emoji,
                "es_hoy": idx == today_idx,
            }

        past_7d_map: Dict[str, dict] = {}
        for idx in range(0, today_idx):
            d_item = _build_day(idx)
            past_7d_map[d_item["fecha"]] = d_item

        daily_7d = [_build_day(idx) for idx in range(today_idx, min(len(daily_times), today_idx + 7))]
        hoy_day = daily_7d[0] if daily_7d else {
            "temp_max": 0.0, "temp_min": 0.0, "sensacion_max": 0.0,
            "uv_max": 0.0, "uv_nivel_max": "Bajo", "uv_clase_max": "low",
            "rad_mj": 0.0, "sunshine_h": 0.0, "hsp": 0.0, "estimated_kwh": 0.0,
        }
        manana = daily_7d[1] if len(daily_7d) > 1 else None

        hourly_times = hourly.get("time") or []
        hourly_t = hourly.get("temperature_2m") or []
        hourly_w = hourly.get("wind_speed_10m") or []
        hourly_gti = hourly.get("global_tilted_irradiance") or []
        hourly_ghi = hourly.get("shortwave_radiation") or []
        hourly_cc = hourly.get("cloud_cover") or []

        hourly_today: List[dict] = []
        for idx, ts_str in enumerate(hourly_times):
            if not str(ts_str).startswith(hoy_iso):
                continue
            try:
                hr = int(str(ts_str)[11:13])
            except Exception:
                continue
            if hr < 6 or hr > 19:
                continue
            gti_val = hourly_gti[idx] if idx < len(hourly_gti) else None
            ghi_val = hourly_ghi[idx] if idx < len(hourly_ghi) else None
            irradiance = float((gti_val if gti_val is not None else ghi_val) or 0.0)
            temp_amb = float((hourly_t[idx] if idx < len(hourly_t) else 25.0) or 25.0)
            wind_kmh = float((hourly_w[idx] if idx < len(hourly_w) else 0.0) or 0.0)
            wind_ms = wind_kmh / 3.6
            cloud_cov = int((hourly_cc[idx] if idx < len(hourly_cc) else 0) or 0)

            if irradiance <= 0.0:
                cell_temp = temp_amb
                estimated_w = 0
            else:
                cell_temp = temp_amb + ((45.0 - 20.0) / 800.0) * irradiance - (0.05 * wind_ms)
                temp_factor = 1.0 + SOLAR_TEMP_COEFF * (cell_temp - 25.0)
                raw_w = (SOLAR_PEAK_KW * 1000.0) * (irradiance / 1000.0) * temp_factor * SOLAR_FIXED_LOSS
                estimated_w = max(0, round(raw_w))

            hourly_today.append({
                "hora": f"{hr:02d}:00",
                "hour_int": hr,
                "estimated_w": estimated_w,
                "irradiance": round(irradiance),
                "cloud_cover": cloud_cov,
                "temp_amb": round(temp_amb, 1),
                "cell_temp": round(cell_temp, 1),
            })

        code = int(cur.get("weather_code", 0) or 0)
        desc, emoji = WMO_WEATHER_MAP.get(code, ("Variable", "🌤️"))
        uv_actual = round(float(cur.get("uv_index") or 0.0), 1)
        uv_nivel_actual, _ = clasificar_uv(uv_actual)

        clima = {
            "ciudad": "Boca del Río, Ver.",
            "temp_actual": round(float(cur.get("temperature_2m", 0.0)), 1),
            "sensacion_actual": round(float(cur.get("apparent_temperature", 0.0)), 1),
            "humedad": int(cur.get("relative_humidity_2m", 0) or 0),
            "nubosidad": int(cur.get("cloud_cover", 0) or 0),
            "temp_max": hoy_day["temp_max"],
            "temp_min": hoy_day["temp_min"],
            "sensacion_max": hoy_day["sensacion_max"],
            "uv_actual": uv_actual,
            "uv_max": hoy_day["uv_max"],
            "uv_nivel_actual": uv_nivel_actual,
            "uv_nivel_max": hoy_day["uv_nivel_max"],
            "uv_clase_max": hoy_day["uv_clase_max"],
            "rad_mj": hoy_day["rad_mj"],
            "sunshine_h": hoy_day["sunshine_h"],
            "hsp": hoy_day["hsp"],
            "descripcion": desc,
            "emoji": emoji,
            "manana": manana,
            "daily_7d": daily_7d,
            "past_7d_map": past_7d_map,
            "hourly_today": hourly_today,
        }
        WEATHER_CACHE["ts"] = ahora
        WEATHER_CACHE["data"] = clima
        return clima
    except Exception:
        return WEATHER_CACHE["data"]  # type: ignore[return-value]


def calcular_meta_diaria(
    hoy_local: date,
    meta_verano: float,
    meta_invierno: float,
    auto_clima: bool,
    clima: Optional[dict],
) -> dict:
    # Verano CFE Tarifa 1CNO en Veracruz: abril (4) a septiembre (9)
    es_verano = es_temporada_verano(hoy_local.month)
    temporada = "verano" if es_verano else "invierno"

    if not auto_clima or clima is None:
        meta = meta_verano if es_verano else meta_invierno
        motivo = f"{'Verano' if es_verano else 'Invierno'} (fija)"
        return {"meta_kwh": round(meta, 1), "temporada": temporada, "motivo": motivo, "uv_factor_pct": 0}

    t_max = float(clima.get("temp_max", 0.0))
    st_max = float(clima.get("sensacion_max", 0.0))
    uv_max = float(clima.get("uv_max") or 0.0)
    uv_label = str(clima.get("uv_nivel_max") or clasificar_uv(uv_max)[0])

    if es_verano:
        if t_max < 28.0:
            meta = meta_verano * 0.85
            motivo = "Verano · Día nublado/fresco"
        elif t_max >= 33.0 or st_max >= 40.0:
            meta = meta_verano * 1.15
            motivo = "Verano · Calor extremo"
        else:
            meta = meta_verano
            motivo = "Verano · Climas 12:00–07:00"
    else:
        if t_max < 22.0:
            meta = meta_invierno * 0.80
            motivo = "Invierno · Día fresco / Norte"
        elif t_max < 26.0:
            meta = meta_invierno
            motivo = "Invierno · Día templado"
        elif t_max < 29.0 and st_max < 36.0:
            ratio = max(0.25, min(0.90, (t_max - 25.0) / 4.0))
            meta = meta_invierno + (meta_verano - meta_invierno) * ratio
            motivo = "Invierno · Día cálido"
        else:
            meta = meta_verano
            motivo = "Invierno · Calor fuerte / Surada"

    if uv_max >= 9.0:
        uv_mult = 1.10
    elif uv_max >= 7.0:
        uv_mult = 1.05
    elif uv_max < 4.5:
        uv_mult = 0.88
    else:
        uv_mult = 1.00

    meta = max(8.0, min(42.0, meta * uv_mult))
    uv_factor_pct = round((uv_mult - 1.0) * 100)
    motivo = f"{motivo} · UV máx {uv_max:.1f} ({uv_label})"

    return {
        "meta_kwh": round(meta, 1),
        "temporada": temporada,
        "motivo": motivo,
        "uv_factor_pct": uv_factor_pct,
    }


def uv_solar_multiplier(uv_max: float) -> float:
    if uv_max >= 9.0:
        return 1.08
    if uv_max >= 7.0:
        return 1.04
    if uv_max < 4.5:
        return 0.88
    return 1.00


def predecir_uso_clima_por_tiempo(temp_max: float, sensacion_max: float, uv_max: float) -> dict:
    temp_ef = 0.65 * temp_max + 0.35 * sensacion_max
    if uv_max >= 9.0:
        uv_bonus = 0.06
    elif uv_max >= 6.0:
        uv_bonus = 0.03
    elif uv_max < 4.0:
        uv_bonus = -0.04
    else:
        uv_bonus = 0.0

    load_factor = round(max(0.75, min(1.30, 1.0 + (temp_ef - 29.0) * 0.025 + uv_bonus)), 2)

    base_h = 4.0 + max(0.0, temp_ef - 24.0) * 1.35
    uv_h = max(0.0, uv_max - 3.0) * 0.35
    uso_esperado_h = round(max(2.0, min(20.0, base_h + uv_h)), 1)

    if temp_ef >= 34.5:
        nivel_calor = "Calor extremo · UV muy alto" if uv_max >= 9.0 else "Calor extremo"
    elif temp_ef >= 30.5:
        nivel_calor = "Calor fuerte · humedad alta"
    elif temp_ef >= 26.5:
        nivel_calor = "Cálido · uso moderado"
    else:
        nivel_calor = "Fresco · poco uso de clima"

    return {
        "load_factor": load_factor,
        "uso_esperado_h": uso_esperado_h,
        "nivel_calor": nivel_calor,
    }


def predecir_generacion_solar_base(
    clima_dia: Optional[dict],
    avg_hist_kwh: float,
    fallback_kwh: float,
) -> float:
    base_hist = avg_hist_kwh if avg_hist_kwh > 0 else fallback_kwh
    if not clima_dia:
        return round(max(4.0, min(40.0, base_hist)), 1)

    rad_mj = float(clima_dia.get("rad_mj") or 0.0)
    if rad_mj > 0:
        hsp = rad_mj / 3.6
        pred = SOLAR_PEAK_KW * hsp * SOLAR_PR
    else:
        uv_max = float(clima_dia.get("uv_max") or 0.0)
        pred = base_hist * uv_solar_multiplier(uv_max)
    return round(max(4.0, min(40.0, pred)), 1)


def calcular_estimado_climas(
    hoy_kwh: float,
    live_total_w: float,
    ahora_local: datetime,
    hist_rows: List[dict],
    clima: Optional[dict],
    meta_kwh: float,
) -> dict:
    actual_1_5t_h = round(hoy_kwh / AC_1_5T_KW, 1)
    actual_2t_h = round(hoy_kwh / AC_2T_KW, 1)
    actual_both_h = round(hoy_kwh / AC_BOTH_KW, 1)

    live_w = float(live_total_w or 0.0)
    if live_w >= AC_BOTH_KW * 1000:
        live_level = "both"
        live_status = f"Cubre 2 climas en vivo ({int(round(live_w))} W)"
    elif live_w >= AC_1_5T_KW * 1000:
        live_level = "one"
        live_status = f"Cubre 1 clima en vivo ({int(round(live_w))} W)"
    elif live_w > 0:
        live_level = "partial"
        live_status = f"Apoyo solar parcial ({int(round(live_w))} W)"
    else:
        live_level = "night"
        live_status = "Sin sol activo (modo nocturno)"

    dias_hist = len(hist_rows)
    if dias_hist > 0:
        avg_hist_kwh = round(sum(float(r["day_total"] or 0.0) for r in hist_rows) / dias_hist, 2)
        avg_at_time = sum(float(r["kwh_at_time"] or 0.0) for r in hist_rows) / dias_hist
    else:
        avg_hist_kwh = round(meta_kwh, 2)
        avg_at_time = 0.0

    if dias_hist > 0 and avg_hist_kwh > 0:
        fraccion_esperada = max(0.0, min(1.0, avg_at_time / avg_hist_kwh))
    else:
        h_dec = ahora_local.hour + (ahora_local.minute / 60.0)
        fraccion_esperada = max(0.0, min(1.0, (h_dec - 6.5) / 11.5))

    base_solar_hoy = predecir_generacion_solar_base(clima, avg_hist_kwh, meta_kwh)

    hora = ahora_local.hour
    if hora >= 19 or fraccion_esperada >= 0.98:
        est_kwh = hoy_kwh
        metodo = "Cierre real del día solar"
    else:
        est_kwh = max(hoy_kwh, base_solar_hoy)
        metodo = "Pronóstico solar (6.6 kWp × HSP × PR 80%)"

    est_kwh = round(min(42.0, est_kwh), 1)

    hoy_t_max = float((clima or {}).get("temp_max") or 28.0)
    hoy_s_max = float((clima or {}).get("sensacion_max") or hoy_t_max)
    hoy_uv_val = float((clima or {}).get("uv_max") or 6.0)
    hoy_pred = predecir_uso_clima_por_tiempo(hoy_t_max, hoy_s_max, hoy_uv_val)

    manana = (clima or {}).get("manana") if clima else None
    if hora >= 19 and manana is not None:
        p_t_max = float(manana["temp_max"])
        p_s_max = float(manana["sensacion_max"])
        p_uv = float(manana["uv_max"])
        p_uv_lbl = str(manana["uv_nivel_max"])
        p_calc = predecir_uso_clima_por_tiempo(p_t_max, p_s_max, p_uv)
        solar_pred = predecir_generacion_solar_base(manana, avg_hist_kwh, meta_kwh)
        prediccion = {
            "objetivo": "manana",
            "titulo": "Predicción para mañana (UV + Temp)",
            "fecha": manana.get("fecha"),
            "temp_max": p_t_max,
            "sensacion_max": p_s_max,
            "uv_max": p_uv,
            "uv_nivel": p_uv_lbl,
            "nivel_calor": p_calc["nivel_calor"],
            "uso_esperado_h": p_calc["uso_esperado_h"],
            "load_factor": p_calc["load_factor"],
            "solar_estimado_kwh": solar_pred,
        }
    else:
        prediccion = {
            "objetivo": "hoy",
            "titulo": "Predicción de uso hoy (UV + Temp)",
            "fecha": ahora_local.date().isoformat(),
            "temp_max": hoy_t_max,
            "sensacion_max": hoy_s_max,
            "uv_max": hoy_uv_val,
            "uv_nivel": str((clima or {}).get("uv_nivel_max") or clasificar_uv(hoy_uv_val)[0]),
            "nivel_calor": hoy_pred["nivel_calor"],
            "uso_esperado_h": hoy_pred["uso_esperado_h"],
            "load_factor": hoy_pred["load_factor"],
            "solar_estimado_kwh": est_kwh,
        }

    return {
        "hoy_kwh": round(hoy_kwh, 2),
        "live_w": round(live_w, 1),
        "hoy_load_factor": hoy_pred["load_factor"],
        "base_solar_hoy_kwh": base_solar_hoy,
        "actual_1_5t_h": actual_1_5t_h,
        "actual_2t_h": actual_2t_h,
        "actual_both_h": actual_both_h,
        "est_1_5t_h": round(est_kwh / AC_1_5T_KW, 1),
        "est_2t_h": round(est_kwh / AC_2T_KW, 1),
        "est_both_h": round(est_kwh / AC_BOTH_KW, 1),
        "estimado_hoy_kwh": est_kwh,
        "live_level": live_level,
        "live_status": live_status,
        "dias_hist": dias_hist,
        "avg_hist_kwh": avg_hist_kwh,
        "hist_1_5t_h": round(avg_hist_kwh / AC_1_5T_KW, 1),
        "hist_both_h": round(avg_hist_kwh / AC_BOTH_KW, 1),
        "fraccion_esperada_pct": round(fraccion_esperada * 100),
        "metodo": metodo,
        "prediccion": prediccion,
        "rates_kw": {
            "ac_1t": AC_1T_KW,
            "ac_1_5t": AC_1_5T_KW,
            "ac_2t": AC_2T_KW,
            "ac_both": AC_BOTH_KW,
        },
    }


app = FastAPI(title="Sistema Solar Dual", docs_url=None, redoc_url=None, openapi_url=None)


# ==========================================
# SEGURIDAD: HEADERS, HASHING Y SESIONES
# ==========================================
@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    elif request.url.path == "/" or request.url.path.startswith("/static/") or request.url.path == "/sw.js":
        response.headers["Cache-Control"] = "no-cache"
    return response


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, iters_str, salt_b64, hash_b64 = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iters = int(iters_str)
        salt = base64.b64decode(salt_b64.encode())
        expected = base64.b64decode(hash_b64.encode())
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def create_session_token(user_id: int, username: str) -> str:
    payload = {
        "uid": user_id,
        "u": username,
        "exp": int(time.time()) + SESSION_TTL_SECONDS,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii")
    sig = hmac.new(WEB_SECRET_KEY.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def decode_session_token(token: str) -> Optional[dict]:
    if not token or "." not in token:
        return None
    try:
        b64, sig = token.split(".", 1)
        expected_sig = hmac.new(
            WEB_SECRET_KEY.encode("utf-8"), b64.encode("ascii"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        payload = json.loads(base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def get_client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if fwd:
        return fwd
    return request.client.host if request.client else "unknown"


def check_rate_limit(ip: str):
    now = time.time()
    recent = [ts for ts in LOGIN_FAILURES.get(ip, []) if now - ts < LOGIN_WINDOW_SECONDS]
    LOGIN_FAILURES[ip] = recent
    if len(recent) >= MAX_LOGIN_ATTEMPTS:
        wait_min = max(1, int((LOGIN_WINDOW_SECONDS - (now - recent[0])) / 60) + 1)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Demasiados intentos fallidos. Espera {wait_min} minutos e intenta de nuevo.",
        )


def record_login_failure(ip: str):
    now = time.time()
    recent = [ts for ts in LOGIN_FAILURES.get(ip, []) if now - ts < LOGIN_WINDOW_SECONDS]
    recent.append(now)
    LOGIN_FAILURES[ip] = recent


def clear_login_failures(ip: str):
    LOGIN_FAILURES.pop(ip, None)


# ==========================================
# BASE DE DATOS POSTGRESQL
# ==========================================
@contextmanager
def get_db():
    conn = psycopg2.connect(
        host=DB_HOST,
        port=DB_PORT,
        database=DB_NAME,
        user=DB_USER,
        password=DB_PASS,
        connect_timeout=10,
        options="-c statement_timeout=15000",
    )
    try:
        yield conn
    finally:
        conn.close()


def init_db():
    for intento in range(1, 11):
        try:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS web_usuarios (
                            id SERIAL PRIMARY KEY,
                            username VARCHAR(64) UNIQUE NOT NULL,
                            nombre VARCHAR(100) NOT NULL,
                            password_hash TEXT NOT NULL,
                            role VARCHAR(16) NOT NULL DEFAULT 'familiar',
                            activo BOOLEAN NOT NULL DEFAULT TRUE,
                            creado_en TIMESTAMP NOT NULL DEFAULT NOW(),
                            ultimo_acceso TIMESTAMP
                        );
                        """
                    )
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS web_config (
                            clave VARCHAR(64) PRIMARY KEY,
                            valor TEXT NOT NULL
                        );
                        """
                    )
                    cur.execute(
                        "CREATE INDEX IF NOT EXISTS idx_mediciones_timestamp ON mediciones (timestamp);"
                    )
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS inversor_diagnostico (
                            inversor VARCHAR(16) PRIMARY KEY,
                            actualizado_en TIMESTAMP NOT NULL,
                            online BOOLEAN NOT NULL DEFAULT TRUE,
                            estado_texto VARCHAR(64),
                            modelo VARCHAR(64),
                            firmware VARCHAR(64),
                            vac DOUBLE PRECISION,
                            iac DOUBLE PRECISION,
                            fac DOUBLE PRECISION,
                            vpv DOUBLE PRECISION,
                            ipv DOUBLE PRECISION,
                            ppv_w DOUBLE PRECISION,
                            pac_w DOUBLE PRECISION,
                            eficiencia_pct DOUBLE PRECISION,
                            temp_c DOUBLE PRECISION,
                            carga_pct DOUBLE PRECISION,
                            pf DOUBLE PRECISION,
                            bus_v DOUBLE PRECISION,
                            iso_kohm DOUBLE PRECISION,
                            gfci_ma DOUBLE PRECISION,
                            dci_ma DOUBLE PRECISION,
                            kwh_mes DOUBLE PRECISION,
                            kwh_anio DOUBLE PRECISION,
                            kwh_total DOUBLE PRECISION,
                            alarma_texto TEXT,
                            alarmas_json TEXT
                        );
                        """
                    )
                    cur.execute(
                        """
                        INSERT INTO web_config (clave, valor)
                        VALUES ('tarifa_mxn_kwh', %s)
                        ON CONFLICT (clave) DO NOTHING;
                        """,
                        (DEFAULT_TARIFA_MXN,),
                    )
                    cur.execute(
                        """
                        INSERT INTO web_config (clave, valor)
                        VALUES ('meta_verano_kwh', '32.0')
                        ON CONFLICT (clave) DO NOTHING;
                        """
                    )
                    cur.execute(
                        """
                        INSERT INTO web_config (clave, valor)
                        VALUES ('meta_invierno_kwh', '18.0')
                        ON CONFLICT (clave) DO NOTHING;
                        """
                    )
                    cur.execute(
                        """
                        INSERT INTO web_config (clave, valor)
                        VALUES ('meta_auto_clima', 'true')
                        ON CONFLICT (clave) DO NOTHING;
                        """
                    )
                    cur.execute("SELECT COUNT(*) FROM web_usuarios WHERE role = 'admin' AND activo = TRUE;")
                    admin_count = cur.fetchone()[0]
                    if admin_count == 0 and WEB_ADMIN_PASS:
                        cur.execute(
                            """
                            INSERT INTO web_usuarios (username, nombre, password_hash, role, activo)
                            VALUES (%s, 'Administrador', %s, 'admin', TRUE)
                            ON CONFLICT (username) DO NOTHING;
                            """,
                            (WEB_ADMIN_USER, hash_password(WEB_ADMIN_PASS)),
                        )
                ensure_tarifas_table(conn)
                conn.commit()
            print("-> [Web] Base de datos inicializada correctamente.")
            return
        except Exception as e:
            print(f"[Web DB Init] Intento {intento}/10 esperando PostgreSQL: {e}")
            time.sleep(2)
    raise RuntimeError("No se pudo conectar a PostgreSQL al iniciar solar_web.")


def _startup_sync_cfe_if_missing() -> None:
    """Sincroniza Tarifa 1CNO del mes en curso si aún no viene del scraper oficial."""
    try:
        hoy_local = (datetime.utcnow() - timedelta(hours=6)).date()
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT fuente FROM tarifas_cfe_1c
                    WHERE anio = %s AND mes = %s AND fuente = 'CFE_SCRAPER'
                    LIMIT 1;
                    """,
                    (hoy_local.year, hoy_local.month),
                )
                existe = cur.fetchone() is not None
        if not existe:
            from scripts.sync_tarifa_cfe import sync_mes_actual
            with get_db() as conn:
                sync_mes_actual(conn=conn)
    except Exception as exc:
        print(f"[Web Startup CFE Sync] Aviso no bloqueante: {exc}")


@app.on_event("startup")
def on_startup():
    init_db()
    threading.Thread(target=_startup_sync_cfe_if_missing, daemon=True).start()


def _get_tarifa_cached(conn, cache: Dict[tuple, dict], anio: int, mes: int) -> dict:
    key = (int(anio), int(mes))
    if key not in cache:
        cache[key] = obtener_tarifa_vigente(conn, key[0], key[1])
    return cache[key]


def get_config_map(cur) -> Dict[str, str]:
    cur.execute("SELECT clave, valor FROM web_config;")
    return {row["clave"]: row["valor"] for row in cur.fetchall()}


# ==========================================
# DEPENDENCIAS DE AUTENTICACIÓN
# ==========================================
def get_current_user(request: Request) -> dict:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    payload = decode_session_token(token) if token else None
    if not payload:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Sesión no iniciada o expirada.")

    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT id, username, nombre, role, activo FROM web_usuarios WHERE id = %s;",
                (payload["uid"],),
            )
            user = cur.fetchone()
    if not user or not user["activo"]:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Usuario inactivo o no encontrado.")
    return dict(user)


def require_admin(user: dict = Depends(get_current_user)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Solo el administrador puede hacer esto.")
    return user


# ==========================================
# MODELOS PYDANTIC
# ==========================================
class LoginPayload(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=128)


class ChangeOwnPasswordPayload(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=128)
    new_password: str = Field(..., min_length=6, max_length=128)


class CreateUserPayload(BaseModel):
    username: str = Field(..., min_length=3, max_length=32)
    nombre: str = Field(..., min_length=2, max_length=80)
    password: str = Field(..., min_length=6, max_length=128)
    role: str = Field("familiar", pattern="^(admin|familiar)$")


class ResetPasswordPayload(BaseModel):
    new_password: str = Field(..., min_length=6, max_length=128)


class SettingsPayload(BaseModel):
    tarifa_mxn_kwh: float = Field(..., gt=0, le=100)
    meta_verano_kwh: float = Field(..., gt=0, le=500)
    meta_invierno_kwh: float = Field(..., gt=0, le=500)
    meta_auto_clima: bool = True


# ==========================================
# RUTAS DE AUTENTICACIÓN
# ==========================================
@app.post("/api/login")
def api_login(body: LoginPayload, request: Request, response: Response):
    ip = get_client_ip(request)
    check_rate_limit(ip)

    username = body.username.strip().lower()
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT id, username, nombre, password_hash, role, activo FROM web_usuarios WHERE username = %s;",
                (username,),
            )
            user = cur.fetchone()

            if not user or not user["activo"] or not verify_password(body.password, user["password_hash"]):
                record_login_failure(ip)
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Usuario o contraseña incorrectos.",
                )

            cur.execute("UPDATE web_usuarios SET ultimo_acceso = NOW() WHERE id = %s;", (user["id"],))
        conn.commit()

    clear_login_failures(ip)
    token = create_session_token(user["id"], user["username"])
    is_https = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=is_https,
        path="/",
    )
    return {
        "user": {
            "id": user["id"],
            "username": user["username"],
            "nombre": user["nombre"],
            "role": user["role"],
        }
    }


@app.post("/api/logout")
def api_logout(response: Response):
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"ok": True}


@app.get("/api/me")
def api_me(user: dict = Depends(get_current_user)):
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cfg = get_config_map(cur)
    hoy_local = (datetime.utcnow() - timedelta(hours=6)).date()
    meta_verano = float(cfg.get("meta_verano_kwh", "32.0"))
    meta_invierno = float(cfg.get("meta_invierno_kwh", "18.0"))
    auto_clima = cfg.get("meta_auto_clima", "true").lower() == "true"
    clima = obtener_clima_boca_del_rio()
    meta_calc = calcular_meta_diaria(hoy_local, meta_verano, meta_invierno, auto_clima, clima)
    return {
        "user": user,
        "today_local": hoy_local.isoformat(),
        "config": {
            "tarifa_mxn_kwh": float(cfg.get("tarifa_mxn_kwh", DEFAULT_TARIFA_MXN)),
            "meta_diaria_kwh": meta_calc["meta_kwh"],
            "meta_verano_kwh": meta_verano,
            "meta_invierno_kwh": meta_invierno,
            "meta_auto_clima": auto_clima,
            "temporada": meta_calc["temporada"],
            "meta_motivo": meta_calc["motivo"],
        },
        "weather": clima,
    }


@app.post("/api/me/password")
def api_change_own_password(body: ChangeOwnPasswordPayload, user: dict = Depends(get_current_user)):
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT password_hash FROM web_usuarios WHERE id = %s;", (user["id"],))
            row = cur.fetchone()
            if not row or not verify_password(body.current_password, row["password_hash"]):
                raise HTTPException(status_code=400, detail="La contraseña actual no es correcta.")
            cur.execute(
                "UPDATE web_usuarios SET password_hash = %s WHERE id = %s;",
                (hash_password(body.new_password), user["id"]),
            )
        conn.commit()
    return {"ok": True}


# ==========================================
# GESTIÓN DE FAMILIARES Y AJUSTES (SOLO ADMIN)
# ==========================================
@app.get("/api/users")
def api_list_users(_: dict = Depends(require_admin)):
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id, username, nombre, role, activo,
                       TO_CHAR(creado_en - interval '6 hours', 'YYYY-MM-DD HH24:MI') AS creado_en,
                       TO_CHAR(ultimo_acceso - interval '6 hours', 'YYYY-MM-DD HH24:MI') AS ultimo_acceso
                FROM web_usuarios
                ORDER BY role ASC, id ASC;
                """
            )
            users = cur.fetchall()
    return {"users": users}


@app.post("/api/users")
def api_create_user(body: CreateUserPayload, _: dict = Depends(require_admin)):
    username = body.username.strip().lower()
    if not USERNAME_RE.match(username):
        raise HTTPException(
            status_code=400,
            detail="El usuario solo puede contener letras minúsculas, números, '.', '_' o '-' (3 a 32 caracteres).",
        )
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT id FROM web_usuarios WHERE username = %s;", (username,))
            if cur.fetchone():
                raise HTTPException(status_code=409, detail="Ese nombre de usuario ya existe.")
            cur.execute(
                """
                INSERT INTO web_usuarios (username, nombre, password_hash, role, activo)
                VALUES (%s, %s, %s, %s, TRUE)
                RETURNING id, username, nombre, role, activo;
                """,
                (username, body.nombre.strip(), hash_password(body.password), body.role),
            )
            created = dict(cur.fetchone())
        conn.commit()
    return {"user": created}


@app.put("/api/users/{user_id}/password")
def api_reset_user_password(user_id: int, body: ResetPasswordPayload, _: dict = Depends(require_admin)):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE web_usuarios SET password_hash = %s WHERE id = %s;",
                (hash_password(body.new_password), user_id),
            )
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="Usuario no encontrado.")
        conn.commit()
    return {"ok": True}


@app.delete("/api/users/{user_id}")
def api_delete_user(user_id: int, admin: dict = Depends(require_admin)):
    if user_id == admin["id"]:
        raise HTTPException(status_code=400, detail="No puedes eliminar tu propia cuenta de administrador.")
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM web_usuarios WHERE id = %s;", (user_id,))
            if cur.rowcount == 0:
                raise HTTPException(status_code=404, detail="Usuario no encontrado.")
        conn.commit()
    return {"ok": True}


@app.put("/api/settings")
def api_update_settings(body: SettingsPayload, _: dict = Depends(require_admin)):
    with get_db() as conn:
        with conn.cursor() as cur:
            pares = [
                ("tarifa_mxn_kwh", f"{body.tarifa_mxn_kwh:.2f}"),
                ("meta_verano_kwh", f"{body.meta_verano_kwh:.1f}"),
                ("meta_invierno_kwh", f"{body.meta_invierno_kwh:.1f}"),
                ("meta_auto_clima", "true" if body.meta_auto_clima else "false"),
            ]
            for clave, valor in pares:
                cur.execute(
                    """
                    INSERT INTO web_config (clave, valor) VALUES (%s, %s)
                    ON CONFLICT (clave) DO UPDATE SET valor = EXCLUDED.valor;
                    """,
                    (clave, valor),
                )
        conn.commit()
    hoy_local = (datetime.utcnow() - timedelta(hours=6)).date()
    clima = obtener_clima_boca_del_rio()
    meta_calc = calcular_meta_diaria(
        hoy_local, body.meta_verano_kwh, body.meta_invierno_kwh, body.meta_auto_clima, clima
    )
    return {
        "ok": True,
        "tarifa_mxn_kwh": round(body.tarifa_mxn_kwh, 2),
        "meta_verano_kwh": round(body.meta_verano_kwh, 1),
        "meta_invierno_kwh": round(body.meta_invierno_kwh, 1),
        "meta_auto_clima": body.meta_auto_clima,
        "meta_diaria_kwh": meta_calc["meta_kwh"],
        "meta_motivo": meta_calc["motivo"],
    }


# ==========================================
# UTILIDADES DE FECHAS (ALINEACIÓN UTC-6)
# ==========================================
def resolve_date_range(start_str: Optional[str], end_str: Optional[str]):
    hoy_local = (datetime.utcnow() - timedelta(hours=6)).date()
    try:
        end_d = date.fromisoformat(end_str) if end_str else hoy_local
    except ValueError:
        raise HTTPException(status_code=400, detail="Fecha 'end' inválida (usa YYYY-MM-DD).")
    try:
        start_d = date.fromisoformat(start_str) if start_str else end_d
    except ValueError:
        raise HTTPException(status_code=400, detail="Fecha 'start' inválida (usa YYYY-MM-DD).")
    if start_d > end_d:
        start_d, end_d = end_d, start_d
    utc_start = datetime(start_d.year, start_d.month, start_d.day) + timedelta(hours=6)
    utc_end = datetime(end_d.year, end_d.month, end_d.day) + timedelta(days=1, hours=6)
    return start_d, end_d, utc_start, utc_end, hoy_local


# ==========================================
# RUTAS DE TELEMETRÍA SOLAR (PROTEGIDAS)
# ==========================================
@app.get("/api/solar/dashboard")
def api_solar_dashboard(
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    _: dict = Depends(get_current_user),
):
    start_d, end_d, utc_start, utc_end, hoy_local = resolve_date_range(start, end)
    dias_rango = (end_d - start_d).days + 1

    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cfg = get_config_map(cur)
            tarifa = float(cfg.get("tarifa_mxn_kwh", DEFAULT_TARIFA_MXN))
            meta_verano = float(cfg.get("meta_verano_kwh", "32.0"))
            meta_invierno = float(cfg.get("meta_invierno_kwh", "18.0"))
            auto_clima = cfg.get("meta_auto_clima", "true").lower() == "true"
            clima = obtener_clima_boca_del_rio()
            meta_calc = calcular_meta_diaria(hoy_local, meta_verano, meta_invierno, auto_clima, clima)

            cur.execute(
                """
                SELECT
                    timestamp,
                    TO_CHAR(timestamp - interval '6 hours', 'YYYY-MM-DD HH24:MI:SS') AS local_ts,
                    EXTRACT(EPOCH FROM (NOW() AT TIME ZONE 'UTC' - timestamp)) AS segundos_atras,
                    growatt_w, growatt_kwh, solis_w, solis_kwh, total_w, total_kwh_hoy
                FROM mediciones
                ORDER BY timestamp DESC
                LIMIT 1;
                """
            )
            latest = cur.fetchone()

            cur.execute(
                """
                SELECT
                    MIN(DATE(timestamp - interval '6 hours')) AS primer_dia,
                    MAX(DATE(timestamp - interval '6 hours')) AS ultimo_dia,
                    COUNT(*) AS total_registros
                FROM mediciones;
                """
            )
            bounds = cur.fetchone()

            hoy_utc_ini = datetime(hoy_local.year, hoy_local.month, hoy_local.day) + timedelta(hours=6)
            hoy_utc_fin = hoy_utc_ini + timedelta(days=1)
            ayer_utc_ini = hoy_utc_ini - timedelta(days=1)
            hist_utc_ini = hoy_utc_ini - timedelta(days=30)
            ahora_local = datetime.utcnow() - timedelta(hours=6)

            cur.execute(
                """
                SELECT
                    COALESCE(MAX(total_kwh_hoy), 0) AS total_kwh,
                    COALESCE(MAX(growatt_kwh), 0) AS growatt_kwh,
                    COALESCE(MAX(solis_kwh), 0) AS solis_kwh,
                    COALESCE(MAX(total_w), 0) AS pico_w,
                    MIN(CASE WHEN total_w > 0 THEN TO_CHAR(timestamp - interval '6 hours', 'HH24:MI') END) AS inicio_sol,
                    MAX(CASE WHEN total_w > 0 THEN TO_CHAR(timestamp - interval '6 hours', 'HH24:MI') END) AS fin_sol,
                    COUNT(*) AS muestras
                FROM mediciones
                WHERE timestamp >= %s AND timestamp < %s;
                """,
                (hoy_utc_ini, hoy_utc_fin),
            )
            hoy_stats = cur.fetchone()

            cur.execute(
                """
                SELECT COALESCE(MAX(total_kwh_hoy), 0) AS ayer_kwh
                FROM mediciones
                WHERE timestamp >= %s AND timestamp < %s;
                """,
                (ayer_utc_ini, hoy_utc_ini),
            )
            ayer_kwh = float(cur.fetchone()["ayer_kwh"] or 0.0)

            cur.execute(
                """
                SELECT
                    DATE(timestamp - interval '6 hours') AS dia,
                    COALESCE(MAX(total_kwh_hoy), 0) AS total_kwh,
                    COALESCE(MAX(growatt_kwh), 0) AS growatt_kwh,
                    COALESCE(MAX(solis_kwh), 0) AS solis_kwh,
                    COALESCE(MAX(total_w), 0) AS pico_w,
                    COALESCE(MAX(growatt_w), 0) AS pico_growatt_w,
                    COALESCE(MAX(solis_w), 0) AS pico_solis_w,
                    MIN(CASE WHEN total_w > 0 THEN TO_CHAR(timestamp - interval '6 hours', 'HH24:MI') END) AS inicio_sol,
                    MAX(CASE WHEN total_w > 0 THEN TO_CHAR(timestamp - interval '6 hours', 'HH24:MI') END) AS fin_sol,
                    COUNT(*) AS muestras
                FROM mediciones
                WHERE timestamp >= %s AND timestamp < %s
                GROUP BY DATE(timestamp - interval '6 hours')
                ORDER BY dia ASC;
                """,
                (utc_start, utc_end),
            )
            daily_rows = cur.fetchall()

            rango_total_kwh = round(sum(float(r["total_kwh"]) for r in daily_rows), 2)
            rango_growatt_kwh = round(sum(float(r["growatt_kwh"]) for r in daily_rows), 2)
            rango_solis_kwh = round(sum(float(r["solis_kwh"]) for r in daily_rows), 2)
            dias_con_datos = len(daily_rows)
            promedio_diario_kwh = round(rango_total_kwh / dias_con_datos, 2) if dias_con_datos else 0.0

            mejor_dia = None
            if daily_rows:
                best = max(daily_rows, key=lambda r: float(r["total_kwh"]))
                mejor_dia = {
                    "dia": best["dia"].isoformat(),
                    "total_kwh": round(float(best["total_kwh"]), 2),
                }

            cur.execute(
                """
                SELECT
                    total_w, growatt_w, solis_w,
                    TO_CHAR(timestamp - interval '6 hours', 'YYYY-MM-DD HH24:MI') AS momento
                FROM mediciones
                WHERE timestamp >= %s AND timestamp < %s AND total_w > 0
                ORDER BY total_w DESC, timestamp ASC
                LIMIT 1;
                """,
                (utc_start, utc_end),
            )
            peak_row = cur.fetchone()

            peor_dia = None
            valid_days = [r for r in daily_rows if float(r["total_kwh"]) > 0] or list(daily_rows)
            if valid_days:
                worst = min(valid_days, key=lambda r: float(r["total_kwh"]))
                peor_dia = {
                    "dia": worst["dia"].isoformat(),
                    "total_kwh": round(float(worst["total_kwh"]), 2),
                }

            cur.execute(
                """
                SELECT
                    ROUND(COALESCE(AVG(CASE WHEN total_w > 0 THEN total_w END), 0)::numeric, 1) AS avg_solar_w,
                    ROUND(COALESCE(AVG(CASE WHEN growatt_w > 0 THEN growatt_w END), 0)::numeric, 1) AS avg_growatt_w,
                    ROUND(COALESCE(AVG(CASE WHEN solis_w > 0 THEN solis_w END), 0)::numeric, 1) AS avg_solis_w,
                    COUNT(*) FILTER (WHERE total_w > 0) AS lecturas_solares,
                    COUNT(*) AS lecturas_rango
                FROM mediciones
                WHERE timestamp >= %s AND timestamp < %s;
                """,
                (utc_start, utc_end),
            )
            range_power_stats = cur.fetchone()

            cur.execute(
                """
                SELECT
                    TO_CHAR(dia, 'YYYY-MM') AS mes,
                    ROUND(SUM(total_kwh)::numeric, 2) AS total_kwh,
                    ROUND(SUM(growatt_kwh)::numeric, 2) AS growatt_kwh,
                    ROUND(SUM(solis_kwh)::numeric, 2) AS solis_kwh,
                    COUNT(*) AS dias
                FROM (
                    SELECT
                        DATE(timestamp - interval '6 hours') AS dia,
                        COALESCE(MAX(total_kwh_hoy), 0) AS total_kwh,
                        COALESCE(MAX(growatt_kwh), 0) AS growatt_kwh,
                        COALESCE(MAX(solis_kwh), 0) AS solis_kwh
                    FROM mediciones
                    GROUP BY DATE(timestamp - interval '6 hours')
                ) d_all
                GROUP BY TO_CHAR(dia, 'YYYY-MM')
                ORDER BY mes DESC
                LIMIT 120;
                """
            )
            monthly_db_rows = list(reversed(cur.fetchall()))

            chart_daily_rows = daily_rows
            if dias_rango == 1:
                chart_utc_ini = utc_end - timedelta(days=7)
                cur.execute(
                    """
                    SELECT
                        DATE(timestamp - interval '6 hours') AS dia,
                        COALESCE(MAX(total_kwh_hoy), 0) AS total_kwh,
                        COALESCE(MAX(growatt_kwh), 0) AS growatt_kwh,
                        COALESCE(MAX(solis_kwh), 0) AS solis_kwh
                    FROM mediciones
                    WHERE timestamp >= %s AND timestamp < %s AND total_w > 0
                    GROUP BY DATE(timestamp - interval '6 hours')
                    ORDER BY dia ASC;
                    """,
                    (chart_utc_ini, utc_end),
                )
                chart_daily_rows = cur.fetchall()

            if dias_rango <= 3:
                cur.execute(
                    """
                    SELECT
                        TO_CHAR(timestamp - interval '6 hours', %s) AS label,
                        ROUND(total_w::numeric, 1) AS total_w,
                        ROUND(growatt_w::numeric, 1) AS growatt_w,
                        ROUND(solis_w::numeric, 1) AS solis_w
                    FROM mediciones
                    WHERE timestamp >= %s AND timestamp < %s
                    ORDER BY timestamp ASC;
                    """,
                    ("HH24:MI" if dias_rango == 1 else "MM-DD HH24:MI", utc_start, utc_end),
                )
            elif dias_rango <= 14:
                cur.execute(
                    """
                    SELECT
                        TO_CHAR(DATE_TRUNC('hour', timestamp - interval '6 hours'), 'MM-DD HH24:00') AS label,
                        ROUND(AVG(total_w)::numeric, 1) AS total_w,
                        ROUND(AVG(growatt_w)::numeric, 1) AS growatt_w,
                        ROUND(AVG(solis_w)::numeric, 1) AS solis_w
                    FROM mediciones
                    WHERE timestamp >= %s AND timestamp < %s
                    GROUP BY DATE_TRUNC('hour', timestamp - interval '6 hours')
                    ORDER BY DATE_TRUNC('hour', timestamp - interval '6 hours') ASC;
                    """,
                    (utc_start, utc_end),
                )
            else:
                cur.execute(
                    """
                    SELECT
                        TO_CHAR(DATE(timestamp - interval '6 hours'), 'YYYY-MM-DD') AS label,
                        ROUND(MAX(total_w)::numeric, 1) AS total_w,
                        ROUND(MAX(growatt_w)::numeric, 1) AS growatt_w,
                        ROUND(MAX(solis_w)::numeric, 1) AS solis_w
                    FROM mediciones
                    WHERE timestamp >= %s AND timestamp < %s AND total_w > 0
                    GROUP BY DATE(timestamp - interval '6 hours')
                    ORDER BY DATE(timestamp - interval '6 hours') ASC;
                    """,
                    (utc_start, utc_end),
                )
            power_rows = cur.fetchall()

            if dias_rango == 1 and start_d == hoy_local:
                today_power_rows = power_rows
            else:
                cur.execute(
                    """
                    SELECT
                        TO_CHAR(timestamp - interval '6 hours', 'HH24:MI') AS label,
                        ROUND(total_w::numeric, 1) AS total_w,
                        ROUND(growatt_w::numeric, 1) AS growatt_w,
                        ROUND(solis_w::numeric, 1) AS solis_w
                    FROM mediciones
                    WHERE timestamp >= %s AND timestamp < %s
                    ORDER BY timestamp ASC;
                    """,
                    (hoy_utc_ini, hoy_utc_fin),
                )
                today_power_rows = cur.fetchall()

            cur.execute(
                """
                SELECT COALESCE(SUM(daily_max), 0) AS all_time_kwh
                FROM (
                    SELECT MAX(total_kwh_hoy) AS daily_max
                    FROM mediciones
                    GROUP BY DATE(timestamp - interval '6 hours')
                ) t_all;
                """
            )
            all_time_kwh = round(float(cur.fetchone()["all_time_kwh"] or 0.0), 2)

            cur.execute(
                """
                SELECT
                    inversor,
                    TO_CHAR(actualizado_en - interval '6 hours', 'YYYY-MM-DD HH24:MI') AS actualizado_local,
                    online, estado_texto, modelo, firmware,
                    vac, iac, fac, vpv, ipv, ppv_w, pac_w, eficiencia_pct,
                    temp_c, carga_pct, pf, bus_v, iso_kohm, gfci_ma, dci_ma,
                    kwh_mes, kwh_anio, kwh_total, alarma_texto, alarmas_json
                FROM inversor_diagnostico;
                """
            )
            diag_rows = {r["inversor"]: dict(r) for r in cur.fetchall()}

            cur.execute(
                """
                SELECT
                    DATE(timestamp - interval '6 hours') AS dia,
                    COALESCE(MAX(total_kwh_hoy), 0) AS day_total,
                    COALESCE(MAX(CASE WHEN (timestamp - interval '6 hours')::time <= %s::time THEN total_kwh_hoy ELSE 0 END), 0) AS kwh_at_time
                FROM mediciones
                WHERE timestamp >= %s AND timestamp < %s
                GROUP BY DATE(timestamp - interval '6 hours')
                HAVING MAX(total_kwh_hoy) >= %s
                ORDER BY dia DESC;
                """,
                (ahora_local.strftime("%H:%M:%S"), hist_utc_ini, hoy_utc_ini, MIN_VALID_DAILY_KWH),
            )
            hist_rows = cur.fetchall()

            cur.execute(
                """
                SELECT
                    EXTRACT(HOUR FROM (timestamp - interval '6 hours'))::int AS hora,
                    ROUND(AVG(total_w)::numeric, 0) AS actual_w
                FROM mediciones
                WHERE timestamp >= %s AND timestamp < %s
                GROUP BY 1
                ORDER BY 1 ASC;
                """,
                (hoy_utc_ini, hoy_utc_fin),
            )
            today_hourly_map = {int(r["hora"]): int(r["actual_w"] or 0) for r in cur.fetchall()}

            t_cache: Dict[tuple, dict] = {}
            tarifa_hoy = _get_tarifa_cached(conn, t_cache, hoy_local.year, hoy_local.month)
            tarifa_rango = _get_tarifa_cached(conn, t_cache, end_d.year, end_d.month)
            for r in daily_rows:
                _get_tarifa_cached(conn, t_cache, r["dia"].year, r["dia"].month)
            for r in chart_daily_rows:
                _get_tarifa_cached(conn, t_cache, r["dia"].year, r["dia"].month)
            for m in monthly_db_rows:
                yr_s, mo_s = str(m["mes"]).split("-", 1)
                _get_tarifa_cached(conn, t_cache, int(yr_s), int(mo_s))
            for d in (clima or {}).get("daily_7d") or []:
                yr_s, mo_s = str(d["fecha"])[:7].split("-", 1)
                _get_tarifa_cached(conn, t_cache, int(yr_s), int(mo_s))

    hoy_kwh_val = float(hoy_stats["total_kwh"] or 0.0)
    ahorro_hoy_res = calcular_ahorro_solar_lapso(
        hoy_kwh_val, DEFAULT_CONSUMO_RED_DIARIO_KWH, 1, tarifa_hoy
    )
    dias_efectivos = dias_con_datos if dias_con_datos > 0 else dias_rango
    ahorro_rango_res = calcular_ahorro_solar_lapso(
        rango_total_kwh,
        DEFAULT_CONSUMO_RED_DIARIO_KWH * max(dias_efectivos, 1),
        max(dias_efectivos, 1),
        tarifa_rango,
    )

    live_data = None
    if latest:
        seg_atras = int(latest["segundos_atras"] or 0)
        hora_local_ahora = (datetime.utcnow() - timedelta(hours=6)).hour
        if seg_atras > 900:
            estado_sistema = "sin_datos"
        elif float(latest["total_w"]) > 0:
            estado_sistema = "generando"
        elif hora_local_ahora < 7 or hora_local_ahora >= 19:
            estado_sistema = "nocturno"
        else:
            estado_sistema = "espera"

        live_data = {
            "timestamp_local": latest["local_ts"],
            "segundos_atras": max(0, seg_atras),
            "estado": estado_sistema,
            "total_w": round(float(latest["total_w"]), 1),
            "growatt_w": round(float(latest["growatt_w"]), 1),
            "solis_w": round(float(latest["solis_w"]), 1),
            "hoy_total_kwh": round(float(hoy_stats["total_kwh"]), 2),
            "hoy_growatt_kwh": round(float(hoy_stats["growatt_kwh"]), 2),
            "hoy_solis_kwh": round(float(hoy_stats["solis_kwh"]), 2),
            "hoy_pico_w": round(float(hoy_stats["pico_w"]), 1),
            "hoy_inicio_sol": hoy_stats["inicio_sol"],
            "hoy_fin_sol": hoy_stats["fin_sol"],
            "hoy_muestras": int(hoy_stats["muestras"]),
            "hoy_ahorro_mxn": ahorro_hoy_res["ahorro_mxn"],
            "ayer_total_kwh": round(ayer_kwh, 2),
        }

    monthly_list = []
    for m in monthly_db_rows:
        yr_s, mo_s = str(m["mes"]).split("-", 1)
        m_tar = t_cache[(int(yr_s), int(mo_s))]
        m_kwh = round(float(m["total_kwh"]), 2)
        m_dias = max(1, int(m["dias"]))
        m_ahorro = calcular_ahorro_solar_lapso(
            m_kwh, DEFAULT_CONSUMO_RED_DIARIO_KWH * m_dias, m_dias, m_tar
        )
        monthly_list.append(
            {
                "mes": m["mes"],
                "total_kwh": m_kwh,
                "growatt_kwh": round(float(m["growatt_kwh"]), 2),
                "solis_kwh": round(float(m["solis_kwh"]), 2),
                "dias": int(m["dias"]),
                "ahorro_mxn": m_ahorro["ahorro_mxn"],
            }
        )

    all_time_ahorro_mxn = round(sum(float(m["ahorro_mxn"]) for m in monthly_list), 2)

    daily_list = [
        {
            "dia": r["dia"].isoformat(),
            "total_kwh": round(float(r["total_kwh"]), 2),
            "growatt_kwh": round(float(r["growatt_kwh"]), 2),
            "solis_kwh": round(float(r["solis_kwh"]), 2),
            "pico_w": round(float(r["pico_w"]), 1),
            "pico_growatt_w": round(float(r["pico_growatt_w"]), 1),
            "pico_solis_w": round(float(r["pico_solis_w"]), 1),
            "inicio_sol": r["inicio_sol"] or "—",
            "fin_sol": r["fin_sol"] or "—",
            "muestras": int(r["muestras"]),
            "ahorro_mxn": calcular_ahorro_solar_lapso(
                float(r["total_kwh"]),
                DEFAULT_CONSUMO_RED_DIARIO_KWH,
                1,
                t_cache[(r["dia"].year, r["dia"].month)],
            )["ahorro_mxn"],
        }
        for r in daily_rows
    ]

    chart_daily_list = [
        {
            "dia": r["dia"].isoformat(),
            "total_kwh": round(float(r["total_kwh"]), 2),
            "growatt_kwh": round(float(r["growatt_kwh"]), 2),
            "solis_kwh": round(float(r["solis_kwh"]), 2),
            "ahorro_mxn": calcular_ahorro_solar_lapso(
                float(r["total_kwh"]),
                DEFAULT_CONSUMO_RED_DIARIO_KWH,
                1,
                t_cache[(r["dia"].year, r["dia"].month)],
            )["ahorro_mxn"],
        }
        for r in chart_daily_rows
    ]

    power_series = {
        "granularity": "5min" if dias_rango <= 3 else ("hourly_avg" if dias_rango <= 14 else "daily_peak"),
        "labels": [r["label"] for r in power_rows],
        "total_w": [float(r["total_w"]) for r in power_rows],
        "growatt_w": [float(r["growatt_w"]) for r in power_rows],
        "solis_w": [float(r["solis_w"]) for r in power_rows],
    }

    today_power_series = {
        "labels": [r["label"] for r in today_power_rows],
        "total_w": [float(r["total_w"]) for r in today_power_rows],
        "growatt_w": [float(r["growatt_w"]) for r in today_power_rows],
        "solis_w": [float(r["solis_w"]) for r in today_power_rows],
    }

    lecturas_solares = int(range_power_stats["lecturas_solares"] or 0) if range_power_stats else 0
    lecturas_rango = int(range_power_stats["lecturas_rango"] or 0) if range_power_stats else 0
    horas_sol_rango = round((lecturas_solares * 5) / 60, 1)
    avg_solar_w = round(float(range_power_stats["avg_solar_w"] or 0.0), 1) if range_power_stats else 0.0
    avg_growatt_w = round(float(range_power_stats["avg_growatt_w"] or 0.0), 1) if range_power_stats else 0.0
    avg_solis_w = round(float(range_power_stats["avg_solis_w"] or 0.0), 1) if range_power_stats else 0.0

    ac_est = calcular_estimado_climas(
        float(hoy_stats["total_kwh"] or 0.0),
        float(latest["total_w"] or 0.0) if latest else 0.0,
        ahora_local,
        hist_rows,
        clima,
        meta_calc["meta_kwh"],
    )

    if auto_clima:
        meta_diaria_unified = ac_est["base_solar_hoy_kwh"]
        rad_info = f"Radiación {clima['rad_mj']} MJ/m² ({clima.get('hsp', 0)} HSP) · " if clima and clima.get("rad_mj") else ""
        uv_info = f"UV máx {clima['uv_max']} ({clima['uv_nivel_max']}) · " if clima else ""
        temp_info = f"{clima['temp_max']}°C · " if clima else ""
        meta_motivo_unified = f"{rad_info}{uv_info}{temp_info}PR {int(SOLAR_PR * 100)}% · Meta climas: {meta_calc['meta_kwh']} kWh"
    else:
        meta_diaria_unified = meta_calc["meta_kwh"]
        meta_motivo_unified = meta_calc["motivo"]

    past_map = (clima or {}).get("past_7d_map") or {}
    real_7d_kwh = 0.0
    est_7d_kwh = 0.0
    valid_soiling_days = 0
    for r in hist_rows:
        d_iso = r["dia"].isoformat()
        if d_iso in past_map and valid_soiling_days < 7:
            est_day = float(past_map[d_iso].get("estimated_kwh") or 0.0)
            if est_day > 0:
                real_7d_kwh += float(r["day_total"] or 0.0)
                est_7d_kwh += est_day
                valid_soiling_days += 1

    if valid_soiling_days >= 3 and est_7d_kwh > 0:
        ratio_pct = round((real_7d_kwh / est_7d_kwh) * 100.0, 1)
        drop_pct = round(max(0.0, 100.0 - ratio_pct), 1)
        soiling_alert = drop_pct > SOILING_ALERT_DROP_PCT
        soiling_msg = (
            "Posible acumulación de polvo/salitre en paneles o falla en un string"
            if soiling_alert
            else f"Rendimiento óptimo ({ratio_pct}% vs modelo climático en {valid_soiling_days} días)"
        )
    else:
        ratio_pct = 100.0
        drop_pct = 0.0
        soiling_alert = False
        soiling_msg = "Calibración climática activa"

    soiling_info = {
        "valid_days": valid_soiling_days,
        "real_7d_kwh": round(real_7d_kwh, 1),
        "est_7d_kwh": round(est_7d_kwh, 1),
        "ratio_pct": ratio_pct,
        "drop_pct": drop_pct,
        "alerta": soiling_alert,
        "mensaje": soiling_msg,
    }

    daily_7d_out = []
    for d in ((clima or {}).get("daily_7d") or []):
        yr_s, mo_s = str(d["fecha"])[:7].split("-", 1)
        d_tar = t_cache[(int(yr_s), int(mo_s))]
        d_ahorro = calcular_ahorro_solar_lapso(
            float(d["estimated_kwh"]), DEFAULT_CONSUMO_RED_DIARIO_KWH, 1, d_tar
        )
        daily_7d_out.append({**d, "ahorro_est_mxn": d_ahorro["ahorro_mxn"]})

    hourly_comparison = []
    for pt in ((clima or {}).get("hourly_today") or []):
        h_int = int(pt["hour_int"])
        actual_w = today_hourly_map.get(h_int) if h_int <= ahora_local.hour else None
        hourly_comparison.append({**pt, "actual_w": actual_w})

    solar_forecast = {
        "today": daily_7d_out[0] if daily_7d_out else None,
        "tomorrow": daily_7d_out[1] if len(daily_7d_out) > 1 else None,
        "daily_7d": daily_7d_out,
        "hourly_today": hourly_comparison,
        "soiling": soiling_info,
    }

    clima_public = (
        {k: v for k, v in clima.items() if k not in ("daily_7d", "past_7d_map", "hourly_today")}
        if clima
        else None
    )

    for inv_k in ("growatt", "solis"):
        if inv_k in diag_rows:
            raw_json = diag_rows[inv_k].pop("alarmas_json", None)
            try:
                diag_rows[inv_k]["alarmas_recientes"] = json.loads(raw_json) if raw_json else []
            except Exception:
                diag_rows[inv_k]["alarmas_recientes"] = []

    g_d = diag_rows.get("growatt")
    s_d = diag_rows.get("solis")
    vacs = [float(x["vac"]) for x in (g_d, s_d) if x and x.get("vac") is not None and float(x["vac"]) > 0]
    facs = [float(x["fac"]) for x in (g_d, s_d) if x and x.get("fac") is not None and float(x["fac"]) > 0]
    vac_red = round(max(vacs), 1) if vacs else None
    fac_red = round(sum(facs) / len(facs), 2) if facs else None
    if vac_red is None:
        estado_red = "sin_datos"
        aviso_red = "Sin lectura reciente de red CFE"
    elif vac_red >= 260.0:
        estado_red = "critico"
        aviso_red = f"Voltaje CFE muy alto ({vac_red} V · límite ~264 V)"
    elif vac_red >= 254.0:
        estado_red = "alto"
        aviso_red = f"Voltaje CFE elevado ({vac_red} V · vigilar)"
    elif vac_red < 205.0:
        estado_red = "bajo"
        aviso_red = f"Voltaje CFE bajo ({vac_red} V)"
    else:
        estado_red = "normal"
        aviso_red = f"Red CFE estable ({vac_red} V)"

    odo_g = round(float(g_d["kwh_total"]), 1) if g_d and g_d.get("kwh_total") is not None else 0.0
    odo_s = round(float(s_d["kwh_total"]), 1) if s_d and s_d.get("kwh_total") is not None else 0.0
    odo_total = round(odo_g + odo_s, 1)
    tarifa_odo = (
        round(all_time_ahorro_mxn / all_time_kwh, 4)
        if all_time_kwh > 0 and all_time_ahorro_mxn > 0
        else float(ahorro_rango_res["precio_excedente_con_iva"])
    )

    inverter_health = {
        "growatt": g_d,
        "solis": s_d,
        "red_cfe": {
            "voltaje_v": vac_red,
            "frecuencia_hz": fac_red,
            "estado": estado_red,
            "aviso": aviso_red,
        },
        "odometro_total": {
            "growatt_kwh": odo_g,
            "solis_kwh": odo_s,
            "total_kwh": odo_total,
            "total_mwh": round(odo_total / 1000.0, 2),
            "ahorro_vida_mxn": round(odo_total * tarifa_odo, 2),
            "tarifa_efectiva_vida_kwh": round(tarifa_odo, 2),
            "co2_vida_ton": round((odo_total * CO2_KG_PER_KWH) / 1000.0, 2),
        },
    }

    return {
        "range": {
            "start": start_d.isoformat(),
            "end": end_d.isoformat(),
            "days": dias_rango,
            "today_local": hoy_local.isoformat(),
            "min_date": bounds["primer_dia"].isoformat() if bounds and bounds["primer_dia"] else hoy_local.isoformat(),
            "max_date": bounds["ultimo_dia"].isoformat() if bounds and bounds["ultimo_dia"] else hoy_local.isoformat(),
            "total_db_rows": int(bounds["total_registros"]) if bounds else 0,
        },
        "config": {
            "tarifa_mxn_kwh": tarifa,
            "tarifa_efectiva_kwh": ahorro_rango_res["tarifa_efectiva_kwh"],
            "cfe_tarifa_actual": ahorro_hoy_res,
            "meta_diaria_kwh": meta_diaria_unified,
            "meta_climas_kwh": meta_calc["meta_kwh"],
            "meta_verano_kwh": meta_verano,
            "meta_invierno_kwh": meta_invierno,
            "meta_auto_clima": auto_clima,
            "temporada": meta_calc["temporada"],
            "meta_motivo": meta_motivo_unified,
            "uv_factor_pct": meta_calc.get("uv_factor_pct", 0),
        },
        "weather": clima_public,
        "solar_forecast": solar_forecast,
        "inverter_health": inverter_health,
        "ac_estimator": ac_est,
        "live": live_data,
        "summary": {
            "total_kwh": rango_total_kwh,
            "total_wh": int(round(rango_total_kwh * 1000)),
            "growatt_kwh": rango_growatt_kwh,
            "solis_kwh": rango_solis_kwh,
            "growatt_pct": round((rango_growatt_kwh / rango_total_kwh) * 100, 1) if rango_total_kwh > 0 else 0.0,
            "solis_pct": round((rango_solis_kwh / rango_total_kwh) * 100, 1) if rango_total_kwh > 0 else 0.0,
            "promedio_diario_kwh": promedio_diario_kwh,
            "avg_solar_w": avg_solar_w,
            "avg_growatt_w": avg_growatt_w,
            "avg_solis_w": avg_solis_w,
            "horas_sol_rango": horas_sol_rango,
            "lecturas_rango": lecturas_rango,
            "dias_con_datos": dias_con_datos,
            "ahorro_mxn": ahorro_rango_res["ahorro_mxn"],
            "tarifa_efectiva_kwh": ahorro_rango_res["tarifa_efectiva_kwh"],
            "cfe_temporada": ahorro_rango_res["temporada"],
            "cfe_temporada_label": ahorro_rango_res["temporada_label"],
            "cfe_tarifa": ahorro_rango_res,
            "co2_evitado_kg": round(rango_total_kwh * CO2_KG_PER_KWH, 1),
            "all_time_kwh": all_time_kwh,
            "all_time_ahorro_mxn": all_time_ahorro_mxn,
            "mejor_dia": mejor_dia,
            "peor_dia": peor_dia,
            "pico_rango": {
                "total_w": round(float(peak_row["total_w"]), 1),
                "growatt_w": round(float(peak_row["growatt_w"]), 1),
                "solis_w": round(float(peak_row["solis_w"]), 1),
                "momento": peak_row["momento"],
            }
            if peak_row
            else None,
        },
        "today_power_series": today_power_series,
        "power_series": power_series,
        "daily": daily_list,
        "chart_daily": chart_daily_list,
        "monthly": monthly_list,
    }


@app.get("/api/solar/export")
def api_export_csv(
    mode: str = Query("daily", pattern="^(daily|raw)$"),
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    _: dict = Depends(get_current_user),
):
    start_d, end_d, utc_start, utc_end, _ = resolve_date_range(start, end)
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)

    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cfg = get_config_map(cur)
            tarifa = float(cfg.get("tarifa_mxn_kwh", DEFAULT_TARIFA_MXN))

            if mode == "daily":
                writer.writerow(
                    [
                        "Fecha (UTC-6)",
                        "Total Generado (kWh)",
                        "Growatt (kWh)",
                        "Solis (kWh)",
                        "Pico Combinado (W)",
                        "Inicio Solar",
                        "Fin Solar",
                        "Ahorro Estimado (MXN)",
                        "Lecturas",
                    ]
                )
                cur.execute(
                    """
                    SELECT
                        DATE(timestamp - interval '6 hours') AS dia,
                        COALESCE(MAX(total_kwh_hoy), 0) AS total_kwh,
                        COALESCE(MAX(growatt_kwh), 0) AS growatt_kwh,
                        COALESCE(MAX(solis_kwh), 0) AS solis_kwh,
                        COALESCE(MAX(total_w), 0) AS pico_w,
                        MIN(CASE WHEN total_w > 0 THEN TO_CHAR(timestamp - interval '6 hours', 'HH24:MI') END) AS inicio_sol,
                        MAX(CASE WHEN total_w > 0 THEN TO_CHAR(timestamp - interval '6 hours', 'HH24:MI') END) AS fin_sol,
                        COUNT(*) AS muestras
                    FROM mediciones
                    WHERE timestamp >= %s AND timestamp < %s AND total_w > 0
                    GROUP BY DATE(timestamp - interval '6 hours')
                    ORDER BY dia ASC;
                    """,
                    (utc_start, utc_end),
                )
                t_cache_exp: Dict[tuple, dict] = {}
                for r in cur.fetchall():
                    tk = float(r["total_kwh"])
                    d_obj = r["dia"]
                    t_dia = _get_tarifa_cached(conn, t_cache_exp, d_obj.year, d_obj.month)
                    ahorro_dia = calcular_ahorro_solar_lapso(
                        tk, DEFAULT_CONSUMO_RED_DIARIO_KWH, 1, t_dia
                    )["ahorro_mxn"]
                    writer.writerow(
                        [
                            d_obj.isoformat(),
                            f"{tk:.2f}",
                            f"{float(r['growatt_kwh']):.2f}",
                            f"{float(r['solis_kwh']):.2f}",
                            f"{float(r['pico_w']):.1f}",
                            r["inicio_sol"] or "",
                            r["fin_sol"] or "",
                            f"{ahorro_dia:.2f}",
                            r["muestras"],
                        ]
                    )
                filename = f"solar_resumen_diario_{start_d}_{end_d}.csv"
            else:
                writer.writerow(
                    [
                        "Fecha y Hora (UTC-6)",
                        "Growatt (W)",
                        "Growatt Hoy (kWh)",
                        "Solis (W)",
                        "Solis Hoy (kWh)",
                        "Total Combinado (W)",
                        "Total Hoy (kWh)",
                    ]
                )
                cur.execute(
                    """
                    SELECT
                        TO_CHAR(timestamp - interval '6 hours', 'YYYY-MM-DD HH24:MI:SS') AS hora_local,
                        growatt_w, growatt_kwh, solis_w, solis_kwh, total_w, total_kwh_hoy
                    FROM mediciones
                    WHERE timestamp >= %s AND timestamp < %s
                    ORDER BY timestamp ASC;
                    """,
                    (utc_start, utc_end),
                )
                for r in cur.fetchall():
                    writer.writerow(
                        [
                            r["hora_local"],
                            f"{float(r['growatt_w']):.2f}",
                            f"{float(r['growatt_kwh']):.2f}",
                            f"{float(r['solis_w']):.2f}",
                            f"{float(r['solis_kwh']):.2f}",
                            f"{float(r['total_w']):.2f}",
                            f"{float(r['total_kwh_hoy']):.2f}",
                        ]
                    )
                filename = f"solar_lecturas_5min_{start_d}_{end_d}.csv"

    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.post("/api/cfe/sync")
def api_sync_tarifa_cfe(_: dict = Depends(require_admin)):
    from scripts.sync_tarifa_cfe import sync_mes_actual

    hoy_local = (datetime.utcnow() - timedelta(hours=6)).date()
    with get_db() as conn:
        synced = sync_mes_actual(conn=conn)
        tarifa_actual = obtener_tarifa_vigente(conn, hoy_local.year, hoy_local.month)
    return {
        "ok": synced is not None,
        "fallback_used": synced is None,
        "tarifa": tarifa_actual,
    }


# ==========================================
# FRONTEND ESTÁTICO
# ==========================================
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def serve_index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/manifest.json")
def serve_manifest():
    return FileResponse(
        os.path.join(STATIC_DIR, "manifest.json"),
        media_type="application/manifest+json",
    )


@app.get("/sw.js")
def serve_sw():
    return FileResponse(
        os.path.join(STATIC_DIR, "sw.js"),
        media_type="application/javascript",
    )
