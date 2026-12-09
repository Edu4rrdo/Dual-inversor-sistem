import os
import sys
import time
import json
import hmac
import base64
import hashlib
from datetime import datetime, timedelta

import psycopg2
import requests
import growattServer
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PORT = int(os.getenv("DB_PORT", "5432"))
DB_NAME = os.getenv("POSTGRES_DB", "")
DB_USER = os.getenv("POSTGRES_USER", "")
DB_PASS = os.getenv("POSTGRES_PASSWORD", "")

GROWATT_USER = os.getenv("GROWATT_USER", "")
GROWATT_PASS = os.getenv("GROWATT_PASS", "")
GROWATT_SN = os.getenv("GROWATT_SN", "")

SOLIS_KEY_ID = os.getenv("SOLIS_KEY_ID", "")
SOLIS_SECRET = os.getenv("SOLIS_SECRET", "")
SOLIS_SN = os.getenv("SOLIS_SN", "")


def solis_post(endpoint: str, payload: dict) -> dict:
    body = json.dumps(payload)
    content_md5 = base64.b64encode(hashlib.md5(body.encode("utf-8")).digest()).decode("utf-8")
    date_str = datetime.utcnow().strftime("%a, %d %b %Y %H:%M:%S GMT")
    param = f"POST\n{content_md5}\napplication/json\n{date_str}\n{endpoint}"
    sign = base64.b64encode(
        hmac.new(SOLIS_SECRET.encode("utf-8"), param.encode("utf-8"), hashlib.sha1).digest()
    ).decode("utf-8")
    headers = {
        "Content-MD5": content_md5,
        "Date": date_str,
        "Authorization": f"API {SOLIS_KEY_ID}:{sign}",
        "Content-Type": "application/json",
    }
    res = requests.post("https://www.soliscloud.com:13333" + endpoint, headers=headers, data=body, timeout=25)
    res.raise_for_status()
    return res.json()


def fetch_solis_daily_history(start_year: int = 2020, end_year: int = 2026) -> dict:
    months_found = []
    for yr in range(start_year, end_year + 1):
        try:
            ry = solis_post("/v1/api/inverterYear", {"sn": SOLIS_SN, "year": str(yr)})
            for m in ry.get("data") or []:
                m_str = str(m.get("dateStr") or "")
                energy = float(m.get("energy") or 0.0)
                if m_str and energy > 0:
                    months_found.append(m_str)
            time.sleep(0.25)
        except Exception as e:
            print(f"[Solis] Aviso consultando anio {yr}: {type(e).__name__}", flush=True)

    months_found = sorted(set(months_found))
    print(f"[Solis] Meses historicos detectados: {len(months_found)}", flush=True)

    daily = {}
    for m_str in months_found:
        try:
            rm = solis_post("/v1/api/inverterMonth", {"sn": SOLIS_SN, "month": m_str})
            for d in rm.get("data") or []:
                d_str = str(d.get("dateStr") or "")
                energy = round(float(d.get("energy") or 0.0), 2)
                if d_str and energy > 0:
                    daily[d_str] = energy
            time.sleep(0.25)
        except Exception as e:
            print(f"[Solis] Aviso en mes {m_str}: {type(e).__name__}", flush=True)
    return daily


def fetch_growatt_september_history(dates_to_check: list) -> dict:
    out = {}
    if not dates_to_check:
        return out
    api = growattServer.GrowattApi(True)
    try:
        api.login(GROWATT_USER, GROWATT_PASS)
        for d_str in dates_to_check:
            try:
                dt_local = datetime.strptime(d_str, "%Y-%m-%d")
                td = api.tlx_data(GROWATT_SN, dt_local)
                raw_pac = (td or {}).get("invPacData") or {}
                parsed = []
                for ts_str, val in raw_pac.items():
                    pw = round(float(val or 0.0), 2)
                    t_loc = datetime.strptime(ts_str, "%Y-%m-%d %H:%M")
                    parsed.append((t_loc, pw))
                parsed.sort(key=lambda x: x[0])

                nonzero = [p for p in parsed if p[1] > 0]
                if not nonzero:
                    continue

                cum_kwh = 0.0
                pts = []
                for idx, (t_loc, pw) in enumerate(parsed):
                    if idx > 0:
                        dt_hours = max(0.0, min(0.25, (t_loc - parsed[idx - 1][0]).total_seconds() / 3600.0))
                    else:
                        dt_hours = 5.0 / 60.0
                    if pw > 0:
                        cum_kwh += (pw * dt_hours) / 1000.0
                    # Solo guardar ventana solar o puntos clave para mantener limpia la BD
                    if 6 <= t_loc.hour <= 20:
                        t_utc = t_loc + timedelta(hours=6)
                        pts.append((t_utc, pw, round(cum_kwh, 2)))

                if pts:
                    out[d_str] = pts
                time.sleep(0.3)
            except Exception as e:
                print(f"[Growatt] Aviso en {d_str}: {type(e).__name__}", flush=True)
    finally:
        try:
            api.session.close()
        except Exception:
            pass
    return out


def main():
    if not DB_NAME or not DB_USER or not DB_PASS:
        print("[Error] Faltan credenciales de PostgreSQL en .env", flush=True)
        sys.exit(1)

    conn = psycopg2.connect(
        host=DB_HOST,
        port=DB_PORT,
        database=DB_NAME,
        user=DB_USER,
        password=DB_PASS,
        connect_timeout=15,
    )
    cur = conn.cursor()
    cur.execute("SELECT DISTINCT DATE(timestamp - interval '6 hours') FROM mediciones;")
    existing_dates = {row[0].isoformat() for row in cur.fetchall() if row[0] is not None}
    print(f"[DB] Dias existentes previos al backfill: {len(existing_dates)}", flush=True)

    solis_daily = fetch_solis_daily_history(2020, 2026)
    print(f"[Solis] Dias recuperables con energia > 0: {len(solis_daily)}", flush=True)

    growatt_candidates = [f"2026-09-{day:02d}" for day in range(1, 12) if f"2026-09-{day:02d}" not in existing_dates]
    growatt_curves = fetch_growatt_september_history(growatt_candidates)
    print(f"[Growatt] Dias recuperados con curva 5-min: {sorted(growatt_curves.keys())}", flush=True)

    missing_dates = sorted((set(solis_daily.keys()) | set(growatt_curves.keys())) - existing_dates)
    if not missing_dates:
        print("[Backfill] No hay dias faltantes por insertar. Todo esta al dia.", flush=True)
        cur.close()
        conn.close()
        return

    rows_to_insert = []
    total_solis_added = 0.0
    total_growatt_added = 0.0

    for d_str in missing_dates:
        s_kwh = round(float(solis_daily.get(d_str, 0.0)), 2)
        total_solis_added += s_kwh

        if d_str in growatt_curves:
            pts = growatt_curves[d_str]
            last_idx = len(pts) - 1
            max_g_kwh = pts[-1][2]
            total_growatt_added += max_g_kwh
            for idx, (t_utc, pw, g_cum) in enumerate(pts):
                sk = s_kwh if idx == last_idx else 0.0
                tk = round(g_cum + sk, 2)
                rows_to_insert.append((t_utc, pw, g_cum, 0.0, sk, pw, tk))
        else:
            dt_local_close = datetime.strptime(d_str, "%Y-%m-%d").replace(hour=18, minute=0, second=0)
            t_utc_close = dt_local_close + timedelta(hours=6)
            rows_to_insert.append((t_utc_close, 0.0, 0.0, 0.0, s_kwh, 0.0, s_kwh))

    cur.executemany(
        """
        INSERT INTO mediciones (timestamp, growatt_w, growatt_kwh, solis_w, solis_kwh, total_w, total_kwh_hoy)
        VALUES (%s, %s, %s, %s, %s, %s, %s);
        """,
        rows_to_insert,
    )
    conn.commit()
    cur.close()
    conn.close()

    print(
        f"[Backfill Completado] Dias nuevos: {len(missing_dates)} ({missing_dates[0]} .. {missing_dates[-1]}) | "
        f"Filas insertadas: {len(rows_to_insert)} | Solis +{total_solis_added:.2f} kWh | Growatt +{total_growatt_added:.2f} kWh",
        flush=True,
    )


if __name__ == "__main__":
    main()
