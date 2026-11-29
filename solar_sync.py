import os
import sys
import time
import signal
import socket
import threading
import requests
import psycopg2
import growattServer
from datetime import datetime, timedelta
from dotenv import load_dotenv
import json
import hashlib
import hmac
import base64

# Forzar salida sin buffer para ver logs en tiempo real en journalctl
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

# Limite global de socket (respaldo para conexiones directas)
socket.setdefaulttimeout(45)

# Cargar variables de entorno desde el .env local del proyecto
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(BASE_DIR, ".env")
load_dotenv(ENV_PATH)

# ==========================================
# CONFIGURACIÓN (CARGADA DESDE .env)
# ==========================================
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

# Configuración Discord
DISCORD_CHANNEL_ID = os.getenv("DISCORD_CHANNEL_ID", "")
DISCORD_STATE_PATH = os.path.join(BASE_DIR, "discord_state.json")
HORA_REPORTE_DIARIO = int(os.getenv("HORA_REPORTE_DIARIO", "19"))
INTERVALO_CHEQUEO_SOL_SEG = 1800  # Si aún hay generación a las 19:00, vuelve a checar cada 30 min
ALERTA_COOLDOWN_SEG = 7200        # Re-notificar cada 2 horas si un problema grave sigue activo

# Timeouts y protecciones contra congelamiento
HTTP_TIMEOUT = (15, 30)       # (connect_timeout, read_timeout) en segundos
API_HARD_TIMEOUT = 60         # Limite duro por intento de API (SIGALRM)
MAX_RETRIES = 3               # Reintentos por inversor en caso de fallo temporal
WATCHDOG_MAX_INACTIVE = 600   # 10 minutos sin completar ciclo -> reinicio forzado
# ==========================================

ultimo_latido = time.time()
dia_actual_local = None
ultimo_kwh_growatt = 0.0
ultimo_kwh_solis = 0.0
growatt_offline_prev = False
solis_offline_prev = False
ultimo_backfill_ts = 0.0

# Contadores de rachas consecutivas para detección inteligente de anomalías
rachas = {
    "api_growatt": 0,
    "api_solis": 0,
    "offline_growatt_dia": 0,
    "offline_solis_dia": 0,
    "asimetria": 0,
    "cero_mediodia": 0,
}

class TimeoutAlarma(Exception):
    pass

def _manejador_alarma(signum, frame):
    raise TimeoutAlarma("Tiempo de espera agotado (SIGALRM)")

signal.signal(signal.SIGALRM, _manejador_alarma)

def validar_configuracion():
    requeridas = [
        "POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD",
        "GROWATT_USER", "GROWATT_PASS", "GROWATT_SN",
        "SOLIS_KEY_ID", "SOLIS_SECRET", "SOLIS_SN"
    ]
    faltantes = [k for k in requeridas if not os.getenv(k)]
    if faltantes:
        print(f"[ERROR CONFIG] Faltan variables obligatorias en .env: {', '.join(faltantes)}", flush=True)
        sys.exit(1)

# ==========================================
# UTILIDADES DE DISCORD Y ESTADO PERSISTENTE
# ==========================================
def obtener_discord_token():
    # Relee .env dinámicamente por si el token se rota sin reiniciar el proceso
    load_dotenv(ENV_PATH, override=True)
    return os.getenv("DISCORD_TOKEN", "").strip()

def cargar_estado_discord():
    estado_base = {
        "ultimo_reporte_fecha": None,
        "alertas_activas": {},
        "ultimo_envio_alerta": {}
    }
    if os.path.exists(DISCORD_STATE_PATH):
        try:
            with open(DISCORD_STATE_PATH, "r", encoding="utf-8") as f:
                cargado = json.load(f)
                estado_base.update(cargado)
        except Exception as e:
            print(f"[Discord State] Aviso leyendo estado: {e}", flush=True)
    return estado_base

def guardar_estado_discord(estado):
    try:
        tmp_path = DISCORD_STATE_PATH + ".tmp"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(estado, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, DISCORD_STATE_PATH)
    except Exception as e:
        print(f"[Discord State] Aviso guardando estado: {e}", flush=True)

def enviar_mensaje_discord(contenido, embed=None):
    token = obtener_discord_token()
    if not token or not DISCORD_CHANNEL_ID:
        print("[Discord] DISCORD_TOKEN o DISCORD_CHANNEL_ID no configurados en .env.", flush=True)
        return False

    url = f"https://discord.com/api/v10/channels/{DISCORD_CHANNEL_ID}/messages"
    headers = {
        "Authorization": f"Bot {token}",
        "Content-Type": "application/json"
    }
    payload = {
        "content": contenido,
        "allowed_mentions": {"parse": ["everyone"]}
    }
    if embed:
        payload["embeds"] = [embed]

    for intento in range(1, 3):
        try:
            with requests.Session() as session:
                res = session.post(url, headers=headers, json=payload, timeout=HTTP_TIMEOUT)
                if res.status_code == 429:
                    retry_after = float(res.json().get("retry_after", 3))
                    time.sleep(min(retry_after, 10))
                    continue
                res.raise_for_status()
                print("-> [Discord] Notificación enviada exitosamente.", flush=True)
                return True
        except Exception as e:
            print(f"[Discord Error] Intento {intento}/2 fallido ({type(e).__name__}).", flush=True)
            if intento < 2:
                time.sleep(2)
    return False

def disparar_alerta_discord(clave, titulo, descripcion, campos=None, cooldown=ALERTA_COOLDOWN_SEG):
    estado = cargar_estado_discord()
    ahora_ts = time.time()
    ultimo_ts = float(estado["ultimo_envio_alerta"].get(clave, 0))

    if clave in estado["alertas_activas"] and (ahora_ts - ultimo_ts) < cooldown:
        return

    ahora_local_str = (datetime.utcnow() - timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
    embed = {
        "title": f"🚨 {titulo}",
        "description": descripcion,
        "color": 0xE74C3C,
        "fields": campos or [],
        "footer": {"text": f"Telemetría Solar • Hora local: {ahora_local_str} (UTC-6)"}
    }
    if enviar_mensaje_discord("@everyone ⚠️ **Aviso del Sistema Solar**", embed=embed):
        estado["alertas_activas"][clave] = {
            "titulo": titulo,
            "desde": ahora_local_str
        }
        estado["ultimo_envio_alerta"][clave] = ahora_ts
        guardar_estado_discord(estado)

def resolver_alerta_discord(clave, titulo_resuelto, detalle):
    estado = cargar_estado_discord()
    if clave not in estado["alertas_activas"]:
        return

    info_previa = estado["alertas_activas"].pop(clave, {})
    estado["ultimo_envio_alerta"].pop(clave, None)
    guardar_estado_discord(estado)

    ahora_local_str = (datetime.utcnow() - timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
    embed = {
        "title": f"✅ {titulo_resuelto}",
        "description": detalle,
        "color": 0x2ECC71,
        "fields": [
            {"name": "Inicio del incidente", "value": info_previa.get("desde", "N/D"), "inline": True},
            {"name": "Restablecido", "value": ahora_local_str, "inline": True}
        ],
        "footer": {"text": f"Telemetría Solar • Hora local: {ahora_local_str} (UTC-6)"}
    }
    enviar_mensaje_discord("@everyone ✅ **Sistema Solar Restablecido**", embed=embed)

# ==========================================
# REPORTE DIARIO DESDE LAS 19:00 HRS (UTC-6)
# ==========================================
def verificar_y_enviar_reporte_diario(ahora_local, hoy_local, total_w_actual, hay_lectura_valida):
    estado = cargar_estado_discord()
    fecha_str = hoy_local.strftime("%Y-%m-%d")
    if estado.get("ultimo_reporte_fecha") == fecha_str:
        return

    ahora_ts = time.time()
    ultimo_chequeo = float(estado.get("ultimo_chequeo_reporte_ts", 0.0))

    if (ahora_ts - ultimo_chequeo) < INTERVALO_CHEQUEO_SOL_SEG and ahora_local.hour < 22:
        return

    if (not hay_lectura_valida or total_w_actual > 0.0) and ahora_local.hour < 22:
        estado["ultimo_chequeo_reporte_ts"] = ahora_ts
        guardar_estado_discord(estado)
        print(
            f"[Reporte Diario] Aun hay generacion activa ({total_w_actual} W). "
            "Se volvera a verificar en 30 minutos...",
            flush=True
        )
        return

    conn = None
    try:
        conn = conectar_bd()
        cur = conn.cursor()

        cur.execute("""
            SELECT
                COALESCE(MAX(total_kwh_hoy), 0),
                COALESCE(MAX(growatt_kwh), 0),
                COALESCE(MAX(solis_kwh), 0),
                COALESCE(MAX(total_w), 0),
                COALESCE(MAX(growatt_w), 0),
                COALESCE(MAX(solis_w), 0),
                MIN(CASE WHEN total_w > 0 THEN TO_CHAR(timestamp - interval '6 hours', 'HH24:MI') END),
                MAX(CASE WHEN total_w > 0 THEN TO_CHAR(timestamp - interval '6 hours', 'HH24:MI') END),
                COUNT(*)
            FROM mediciones
            WHERE DATE(timestamp - interval '6 hours') = %s;
        """, (hoy_local,))
        row = cur.fetchone()
        total_kwh, g_kwh, s_kwh, pico_total_w, pico_g_w, pico_s_w, inicio_sol, fin_sol, muestras = row

        cur.execute("""
            SELECT TO_CHAR(timestamp - interval '6 hours', 'HH24:MI')
            FROM mediciones
            WHERE DATE(timestamp - interval '6 hours') = %s
              AND total_w > 0
            ORDER BY total_w DESC, timestamp ASC
            LIMIT 1;
        """, (hoy_local,))
        fila_pico = cur.fetchone()
        hora_pico = fila_pico[0] if fila_pico else "N/D"

        ayer_local = hoy_local - timedelta(days=1)
        cur.execute("""
            SELECT COALESCE(MAX(total_kwh_hoy), 0)
            FROM mediciones
            WHERE DATE(timestamp - interval '6 hours') = %s;
        """, (ayer_local,))
        ayer_kwh = float(cur.fetchone()[0] or 0.0)

        primer_dia_mes = hoy_local.replace(day=1)
        cur.execute("""
            SELECT COALESCE(SUM(daily_max), 0)
            FROM (
                SELECT MAX(total_kwh_hoy) AS daily_max
                FROM mediciones
                WHERE DATE(timestamp - interval '6 hours') >= %s
                  AND DATE(timestamp - interval '6 hours') <= %s
                GROUP BY DATE(timestamp - interval '6 hours')
            ) t_mes;
        """, (primer_dia_mes, hoy_local))
        mes_kwh = float(cur.fetchone()[0] or 0.0)
        cur.close()

        total_kwh = float(total_kwh)
        g_kwh = float(g_kwh)
        s_kwh = float(s_kwh)
        pico_total_w = float(pico_total_w)
        pico_g_w = float(pico_g_w)
        pico_s_w = float(pico_s_w)

        pct_g = (g_kwh / total_kwh * 100.0) if total_kwh > 0 else 0.0
        pct_s = (s_kwh / total_kwh * 100.0) if total_kwh > 0 else 0.0

        if ayer_kwh > 0:
            diff = total_kwh - ayer_kwh
            diff_pct = (diff / ayer_kwh) * 100.0
            signo = "+" if diff >= 0 else ""
            comp_ayer = f"{signo}{diff:.2f} kWh ({signo}{diff_pct:.1f}% vs ayer: {ayer_kwh:.2f} kWh)"
        else:
            comp_ayer = "Sin datos del día anterior"

        ventana_solar = f"{inicio_sol} a {fin_sol} hrs" if (inicio_sol and fin_sol) else "Sin radiación registrada"
        ahora_local_str = (datetime.utcnow() - timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")

        embed = {
            "title": f"☀️ Reporte Diario de Generación Solar — {fecha_str}",
            "description": "Resumen automático al cierre solar de la planta (**Growatt + Solis**).",
            "color": 0xF1C40F if total_kwh > 0 else 0xE67E22,
            "fields": [
                {
                    "name": "⚡ Energía Total Hoy",
                    "value": f"**{total_kwh:.2f} kWh**\n_{comp_ayer}_",
                    "inline": False
                },
                {
                    "name": "🟢 Inversor Growatt",
                    "value": f"**{g_kwh:.2f} kWh** ({pct_g:.1f}%)\nPico: `{pico_g_w:.0f} W`",
                    "inline": True
                },
                {
                    "name": "🔵 Inversor Solis",
                    "value": f"**{s_kwh:.2f} kWh** ({pct_s:.1f}%)\nPico: `{pico_s_w:.0f} W`",
                    "inline": True
                },
                {
                    "name": "🔥 Potencia Pico Combinada",
                    "value": f"**{pico_total_w:.1f} W** (a las `{hora_pico} hrs`)",
                    "inline": False
                },
                {
                    "name": "🌅 Ventana de Generación",
                    "value": f"`{ventana_solar}`",
                    "inline": True
                },
                {
                    "name": "📅 Acumulado del Mes",
                    "value": f"**{mes_kwh:.2f} kWh**",
                    "inline": True
                },
                {
                    "name": "🗄️ Registros Guardados Hoy",
                    "value": f"`{muestras}` lecturas en PostgreSQL",
                    "inline": True
                }
            ],
            "footer": {"text": f"Reporte generado: {ahora_local_str} (UTC-6)"}
        }

        if enviar_mensaje_discord(f"@everyone 📊 **Reporte Solar del Día ({fecha_str})**", embed=embed):
            estado["ultimo_reporte_fecha"] = fecha_str
            estado.pop("ultimo_chequeo_reporte_ts", None)
            guardar_estado_discord(estado)
            print(f"-> [Discord] Reporte diario al cierre solar ({fecha_str}) enviado con exito.", flush=True)
    except Exception as e:
        print(f"[Discord Reporte Error] No se pudo generar/enviar reporte diario: {type(e).__name__}: {e}", flush=True)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

# ==========================================
# MONITOR DE SALUD Y ANOMALÍAS ("ALGO RARO")
# ==========================================
def evaluar_salud_y_alertas(ahora_local, g_pac, g_today, g_offline, s_pac, s_today, s_offline, db_ok, total_kwh):
    hora_dec = ahora_local.hour + (ahora_local.minute / 60.0)
    en_horario_solar = (8.5 <= hora_dec <= 17.0)
    en_mediodia = (11.0 <= hora_dec <= 15.0)

    if not db_ok:
        disparar_alerta_discord(
            "db_error",
            "Error Guardando en Base de Datos PostgreSQL",
            "El servicio no pudo insertar las mediciones solares en PostgreSQL tras 3 reintentos.",
            [{"name": "Acción recomendada", "value": "Verificar contenedor `solar_postgres` y espacio en disco en el VPS.", "inline": False}]
        )
    else:
        resolver_alerta_discord("db_error", "Base de Datos PostgreSQL Restablecida", "Las mediciones solares volvieron a guardarse correctamente en PostgreSQL.")

    if g_pac is None:
        rachas["api_growatt"] += 1
        if rachas["api_growatt"] >= 3:
            disparar_alerta_discord(
                "api_growatt",
                "Fallo de Comunicación con API de Growatt",
                f"La API de Growatt lleva **{rachas['api_growatt']} ciclos seguidos** (~{rachas['api_growatt']*5} min) sin responder.",
                [{"name": "Inversor afectado", "value": "Growatt", "inline": True}],
                cooldown=10800
            )
    else:
        rachas["api_growatt"] = 0
        resolver_alerta_discord("api_growatt", "API de Growatt en Línea", "La conexión con los servidores de Growatt se restableció.")

    if s_pac is None:
        rachas["api_solis"] += 1
        if rachas["api_solis"] >= 3:
            disparar_alerta_discord(
                "api_solis",
                "Fallo de Comunicación con API de SolisCloud",
                f"La API de SolisCloud lleva **{rachas['api_solis']} ciclos seguidos** (~{rachas['api_solis']*5} min) fallando.",
                [{"name": "Inversor afectado", "value": "Solis", "inline": True}],
                cooldown=10800
            )
    else:
        rachas["api_solis"] = 0
        resolver_alerta_discord("api_solis", "API de SolisCloud en Línea", "La conexión con los servidores de SolisCloud se restableció.")

    if g_pac is not None and g_offline and en_horario_solar:
        rachas["offline_growatt_dia"] += 1
        if rachas["offline_growatt_dia"] >= 3:
            disparar_alerta_discord(
                "offline_growatt_dia",
                "Inversor Growatt Desconectado (OFFLINE) en Horario Solar",
                "La antena WiFi / inversor **Growatt** lleva más de **15 minutos sin conexión** en pleno día. Revisa el WiFi del sitio o las pastillas eléctricas.",
                [
                    {"name": "Inversor", "value": "Growatt", "inline": True},
                    {"name": "Energía acumulada hoy", "value": f"`{g_today or 0.0:.2f} kWh`", "inline": True}
                ]
            )
    elif g_pac is not None and not g_offline:
        rachas["offline_growatt_dia"] = 0
        resolver_alerta_discord("offline_growatt_dia", "Inversor Growatt Reconectado (ONLINE)", f"El inversor Growatt volvió a reportar en línea (`{g_pac:.1f} W`).")

    if s_pac is not None and s_offline and en_horario_solar:
        rachas["offline_solis_dia"] += 1
        if rachas["offline_solis_dia"] >= 3:
            disparar_alerta_discord(
                "offline_solis_dia",
                "Inversor Solis Desconectado (OFFLINE) en Horario Solar",
                "La antena WiFi / inversor **Solis** lleva más de **15 minutos sin conexión** en pleno día. Revisa el WiFi del sitio o las pastillas eléctricas.",
                [
                    {"name": "Inversor", "value": "Solis", "inline": True},
                    {"name": "Energía acumulada hoy", "value": f"`{s_today or 0.0:.2f} kWh`", "inline": True}
                ]
            )
    elif s_pac is not None and not s_offline:
        rachas["offline_solis_dia"] = 0
        resolver_alerta_discord("offline_solis_dia", "Inversor Solis Reconectado (ONLINE)", f"El inversor Solis volvió a reportar en línea (`{s_pac:.1f} W`).")

    if (
        en_horario_solar
        and g_pac is not None and s_pac is not None
        and not g_offline and not s_offline
    ):
        g_cero_raro = (g_pac == 0.0 and s_pac >= 400.0)
        s_cero_raro = (s_pac == 0.0 and g_pac >= 400.0)
        if g_cero_raro or s_cero_raro:
            rachas["asimetria"] += 1
            if rachas["asimetria"] >= 3:
                caido = "Growatt" if g_cero_raro else "Solis"
                activo = f"Solis ({s_pac:.0f} W)" if g_cero_raro else f"Growatt ({g_pac:.0f} W)"
                disparar_alerta_discord(
                    "asimetria_inversores",
                    f"Anomalía Detectada: {caido} en 0 W mientras el otro genera",
                    f"**{caido}** aparece en línea pero lleva **15 minutos marcando `0 W`**, mientras que **{activo}** está generando normalmente. Posible falla de generación, alarma de red o pastilla abierta.",
                    [
                        {"name": "Growatt", "value": f"`{g_pac:.1f} W` (`{g_today or 0:.2f} kWh`)", "inline": True},
                        {"name": "Solis", "value": f"`{s_pac:.1f} W` (`{s_today or 0:.2f} kWh`)", "inline": True}
                    ]
                )
        elif g_pac > 50.0 and s_pac > 50.0:
            rachas["asimetria"] = 0
            resolver_alerta_discord(
                "asimetria_inversores",
                "Generación Normalizada en Ambos Inversores",
                f"Ambos inversores están generando simultáneamente (`Growatt: {g_pac:.0f} W`, `Solis: {s_pac:.0f} W`)."
            )

    if en_mediodia and total_kwh == 0.0:
        rachas["cero_mediodia"] += 1
        if rachas["cero_mediodia"] >= 3:
            disparar_alerta_discord(
                "cero_mediodia",
                "Sin Generación Solar Registrada a Mediodía (0.00 kWh)",
                "Son más de las 11:00 AM y el sistema sigue acumulando **0.00 kWh** entre ambos inversores.",
                [
                    {"name": "Estado Growatt", "value": "OFFLINE" if g_offline else f"ONLINE ({g_pac or 0:.0f} W)", "inline": True},
                    {"name": "Estado Solis", "value": "OFFLINE" if s_offline else f"ONLINE ({s_pac or 0:.0f} W)", "inline": True}
                ],
                cooldown=10800
            )
    elif total_kwh > 0.1:
        rachas["cero_mediodia"] = 0
        resolver_alerta_discord("cero_mediodia", "Generación Solar Detectada Hoy", f"El sistema ya registra `{total_kwh:.2f} kWh` acumulados hoy.")

# ==========================================
# BASE DE DATOS Y LECTURA DE INVERSORES
# ==========================================
def vigilar_proceso():
    while True:
        time.sleep(30)
        inactivo = time.time() - ultimo_latido
        if inactivo > WATCHDOG_MAX_INACTIVE:
            print(f"[WATCHDOG CRITICO] El ciclo principal lleva {int(inactivo)}s bloqueado. Forzando reinicio...", flush=True)
            try:
                enviar_mensaje_discord(
                    "@everyone ⚠️ **Watchdog de Seguridad Activado**",
                    embed={
                        "title": "🔄 Reinicio Automático de Servicio Solar",
                        "description": f"El ciclo de recolección estuvo bloqueado por `{int(inactivo)}s`. El Watchdog reinició automáticamente `solar_sync.service`.",
                        "color": 0xE67E22
                    }
                )
            except Exception:
                pass
            os._exit(1)

def conectar_bd():
    return psycopg2.connect(
        host=DB_HOST,
        port=DB_PORT,
        database=DB_NAME,
        user=DB_USER,
        password=DB_PASS,
        connect_timeout=15,
        options="-c statement_timeout=15000"
    )

def guardar_en_bd(datos):
    for intento in range(1, 4):
        conn = None
        try:
            conn = conectar_bd()
            cur = conn.cursor()
            query = """
                INSERT INTO mediciones (timestamp, growatt_w, growatt_kwh, solis_w, solis_kwh, total_w, total_kwh_hoy)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
            """
            cur.execute(query, (
                datos['timestamp'], datos['growatt_w'], datos['growatt_kwh'],
                datos['solis_w'], datos['solis_kwh'], datos['total_w'], datos['total_kwh_hoy']
            ))
            conn.commit()
            cur.close()
            print("-> Datos guardados en PostgreSQL exitosamente.", flush=True)
            return True
        except Exception as e:
            print(f"[Error DB] Intento {intento}/3 no se pudo guardar ({type(e).__name__}).", flush=True)
            if intento < 3:
                time.sleep(3)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return False

def _crear_api_growatt():
    api = growattServer.GrowattApi(True)
    orig_request = api.session.request
    def request_con_timeout(method, url, **kwargs):
        kwargs.setdefault('timeout', HTTP_TIMEOUT)
        return orig_request(method, url, **kwargs)
    api.session.request = request_con_timeout
    return api

def _intento_leer_growatt():
    api = _crear_api_growatt()
    try:
        login_response = api.login(GROWATT_USER, GROWATT_PASS)
        
        if not login_response or 'user' not in login_response:
            print("[Growatt] Error de autenticacion.", flush=True)
            return None, None, True
            
        user_id = login_response['user']['id']
        plant_list = api.plant_list(user_id)
        
        if not plant_list or not plant_list.get('data'):
            return None, None, True
            
        plant_id = plant_list['data'][0]['plantId']
        
        dispositivos = api.device_list(plant_id)
        if isinstance(dispositivos, dict):
            inversores = dispositivos.get('data', [])
        else:
            inversores = dispositivos
            
        if not inversores or len(inversores) == 0:
            return None, None, True
            
        inv = inversores[0]
        is_lost = bool(inv.get('lost', False)) or str(inv.get('deviceStatus', '')) == '-1'
        pac = float(inv.get('power', 0.0))
        e_today = float(inv.get('eToday', 0.0))

        if is_lost:
            print(f"[ALERTA Growatt] Inversor/Datalogger OFFLINE en sitio (lost={inv.get('lost')}, status={inv.get('deviceStatus')}).", flush=True)
        
        return pac, e_today, is_lost
    finally:
        try:
            api.session.close()
        except Exception:
            pass

def leer_growatt():
    for intento in range(1, MAX_RETRIES + 1):
        signal.alarm(API_HARD_TIMEOUT)
        try:
            pac, e_today, is_lost = _intento_leer_growatt()
            if pac is not None:
                return pac, e_today, is_lost
        except TimeoutAlarma:
            print(f"[Growatt] Timeout duro ({API_HARD_TIMEOUT}s) en intento {intento}/{MAX_RETRIES}.", flush=True)
        except Exception as e:
            print(f"[Growatt] Error en intento {intento}/{MAX_RETRIES} ({type(e).__name__}).", flush=True)
        finally:
            signal.alarm(0)
        if intento < MAX_RETRIES:
            time.sleep(5)
    return None, None, True

def _firmar_headers_solis(body, endpoint):
    md5 = hashlib.md5(body.encode('utf-8')).digest()
    content_md5 = base64.b64encode(md5).decode('utf-8')
    date_str = datetime.utcnow().strftime("%a, %d %b %Y %H:%M:%S GMT")
    param = f"POST\n{content_md5}\napplication/json\n{date_str}\n{endpoint}"
    sign = base64.b64encode(hmac.new(SOLIS_SECRET.encode('utf-8'), param.encode('utf-8'), hashlib.sha1).digest()).decode('utf-8')
    auth = f"API {SOLIS_KEY_ID}:{sign}"
    return {
        'Content-MD5': content_md5,
        'Date': date_str,
        'Authorization': auth,
        'Content-Type': 'application/json'
    }

def _intento_leer_solis():
    endpoint = '/v1/api/inverterDetail'
    url = 'https://www.soliscloud.com:13333' + endpoint
    body = json.dumps({"sn": SOLIS_SN})
    headers = _firmar_headers_solis(body, endpoint)
    
    with requests.Session() as session:
        res = session.post(url, headers=headers, data=body, timeout=HTTP_TIMEOUT)
        res.raise_for_status()
        res_json = res.json()
    
    data = res_json.get('data', {})
    pac_raw = float(data.get('pac', 0.0)) * 1000
    state = int(data.get('state', 1))
    collector_state = int(data.get('collectorState', 1))
    time_str = data.get('dataTimestampStr', data.get('timeStr', 'N/D'))
    is_offline = (state == 2 or collector_state == 2)

    if is_offline:
        print(f"[ALERTA Solis] Inversor/Datalogger WiFi OFFLINE en sitio (state={state}, collectorState={collector_state}, ultima conexion: {time_str}).", flush=True)

    if pac_raw <= 20.0 or is_offline:
        pac = 0.0
    else:
        pac = pac_raw

    e_today = float(data.get('eToday', 0.0)) 
    return pac, e_today, is_offline

def leer_solis():
    for intento in range(1, MAX_RETRIES + 1):
        signal.alarm(API_HARD_TIMEOUT)
        try:
            pac, e_today, is_offline = _intento_leer_solis()
            if pac is not None:
                return pac, e_today, is_offline
        except TimeoutAlarma:
            print(f"[Solis] Timeout duro ({API_HARD_TIMEOUT}s) en intento {intento}/{MAX_RETRIES}.", flush=True)
        except Exception as e:
            print(f"[Solis] Error conexion en intento {intento}/{MAX_RETRIES} ({type(e).__name__}).", flush=True)
        finally:
            signal.alarm(0)
        if intento < MAX_RETRIES:
            time.sleep(5)
    return None, None, True

def recuperar_huecos_intradia(hoy_local, g_online, s_online):
    if not g_online and not s_online:
        return
    conn = None
    try:
        conn = conectar_bd()
        cur = conn.cursor()
        cur.execute("""
            SELECT id, timestamp, growatt_w, growatt_kwh, solis_w, solis_kwh
            FROM mediciones
            WHERE DATE(timestamp - interval '6 hours') = %s
              AND EXTRACT(HOUR FROM (timestamp - interval '6 hours')) BETWEEN 7 AND 18
              AND (growatt_w = 0 OR solis_w = 0)
              AND timestamp < (NOW() - interval '10 minutes')
            ORDER BY timestamp ASC;
        """, (hoy_local,))
        huecos = cur.fetchall()
        if not huecos:
            cur.close()
            return

        fecha_str = hoy_local.strftime("%Y-%m-%d")
        solis_pts = []
        growatt_pts = []

        if s_online and any(float(r[4]) == 0.0 for r in huecos):
            try:
                endpoint = '/v1/api/inverterDay'
                url = 'https://www.soliscloud.com:13333' + endpoint
                body = json.dumps({"sn": SOLIS_SN, "time": fecha_str, "timeZone": -6})
                headers = _firmar_headers_solis(body, endpoint)
                with requests.Session() as session:
                    res = session.post(url, headers=headers, data=body, timeout=HTTP_TIMEOUT).json()
                for pt in res.get('data', []):
                    t_local = datetime.strptime(pt['timeStr'], '%Y-%m-%d %H:%M:%S')
                    t_utc = t_local + timedelta(hours=6)
                    pw = float(pt.get('pac', 0.0))
                    if pw <= 20.0:
                        pw = 0.0
                    ek = float(pt.get('eToday', 0.0))
                    solis_pts.append((t_utc, pw, ek))
            except Exception as e:
                print(f"[Backfill Solis] Aviso ({type(e).__name__}).", flush=True)

        if g_online and any(float(r[2]) == 0.0 for r in huecos):
            api = None
            try:
                api = _crear_api_growatt()
                api.login(GROWATT_USER, GROWATT_PASS)
                td = api.tlx_data(GROWATT_SN, datetime(hoy_local.year, hoy_local.month, hoy_local.day))
                for t_str, pw_val in (td.get('invPacData') or {}).items():
                    t_local = datetime.strptime(t_str, '%Y-%m-%d %H:%M')
                    t_utc = t_local + timedelta(hours=6)
                    growatt_pts.append((t_utc, float(pw_val)))
            except Exception as e:
                print(f"[Backfill Growatt] Aviso ({type(e).__name__}).", flush=True)
            finally:
                if api:
                    try:
                        api.session.close()
                    except Exception:
                        pass

        actualizados = 0
        for row_id, ts, gw, gk, sw, sk in huecos:
            new_gw, new_gk = float(gw), float(gk)
            new_sw, new_sk = float(sw), float(sk)
            cambio = False

            if new_sw == 0.0 and solis_pts:
                cercano = min(solis_pts, key=lambda x: abs((x[0] - ts).total_seconds()))
                if abs((cercano[0] - ts).total_seconds()) <= 600 and cercano[1] > 0:
                    new_sw = round(cercano[1], 2)
                    new_sk = max(new_sk, round(cercano[2], 2))
                    cambio = True

            if new_gw == 0.0 and growatt_pts:
                cercano_g = min(growatt_pts, key=lambda x: abs((x[0] - ts).total_seconds()))
                if abs((cercano_g[0] - ts).total_seconds()) <= 600 and cercano_g[1] > 0:
                    new_gw = round(cercano_g[1], 2)
                    cambio = True

            if cambio:
                new_tw = round(new_gw + new_sw, 2)
                new_tk = round(new_gk + new_sk, 2)
                cur.execute("""
                    UPDATE mediciones
                    SET growatt_w = %s, growatt_kwh = %s, solis_w = %s, solis_kwh = %s, total_w = %s, total_kwh_hoy = %s
                    WHERE id = %s
                """, (new_gw, new_gk, new_sw, new_sk, new_tw, new_tk, row_id))
                actualizados += 1

        if actualizados > 0:
            conn.commit()
            print(f"[Backfill Automatico] Se recuperaron {actualizados} registros intradia desde la nube tras reconexion.", flush=True)
        cur.close()
    except Exception as e:
        print(f"[Backfill Error] {type(e).__name__}", flush=True)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

def ejecutar_ciclo():
    global ultimo_latido, dia_actual_local, ultimo_kwh_growatt, ultimo_kwh_solis
    global growatt_offline_prev, solis_offline_prev, ultimo_backfill_ts

    ultimo_latido = time.time()
    ahora_dt = datetime.utcnow()
    ahora = ahora_dt.strftime("%Y-%m-%d %H:%M:%S")
    ahora_local = ahora_dt - timedelta(hours=6)
    hoy_local = ahora_local.date()

    if dia_actual_local != hoy_local:
        dia_actual_local = hoy_local
        ultimo_kwh_growatt = 0.0
        ultimo_kwh_solis = 0.0

    print(f"\n[{ahora} UTC | {ahora_local.strftime('%H:%M:%S')} Local] --- Recolectando telemetria solar ---", flush=True)

    g_pac, g_today, g_offline = leer_growatt()
    s_pac, s_today, s_offline = leer_solis()

    print(f"Growatt: {g_pac if g_pac is not None else 'N/D'} W | {g_today if g_today is not None else 'N/D'} kWh hoy {'(OFFLINE)' if g_offline else '(ONLINE)'}", flush=True)
    print(f"Solis:   {s_pac if s_pac is not None else 'N/D'} W | {s_today if s_today is not None else 'N/D'} kWh hoy {'(OFFLINE)' if s_offline else '(ONLINE)'}", flush=True)

    db_ok = True
    total_w = 0.0
    hay_lectura = (g_pac is not None or s_pac is not None)
    total_kwh = round(ultimo_kwh_growatt + ultimo_kwh_solis, 2)

    if hay_lectura:
        w_growatt = g_pac if g_pac is not None else 0.0
        if g_today is not None and g_today > ultimo_kwh_growatt:
            ultimo_kwh_growatt = g_today
        kwh_growatt = max(g_today if g_today is not None else 0.0, ultimo_kwh_growatt)

        w_solis = s_pac if s_pac is not None else 0.0
        if s_today is not None and s_today > ultimo_kwh_solis:
            ultimo_kwh_solis = s_today
        kwh_solis = max(s_today if s_today is not None else 0.0, ultimo_kwh_solis)

        total_w = round(w_growatt + w_solis, 2)
        total_kwh = round(kwh_growatt + kwh_solis, 2)

        print(f"==> TOTAL COMBINADO: {total_w} W  |  {total_kwh} kWh hoy", flush=True)
        
        datos = {
            "timestamp": ahora,
            "growatt_w": w_growatt,
            "growatt_kwh": kwh_growatt,
            "solis_w": w_solis,
            "solis_kwh": kwh_solis,
            "total_w": total_w,
            "total_kwh_hoy": total_kwh
        }
        db_ok = guardar_en_bd(datos)

        g_online = (g_pac is not None and not g_offline)
        s_online = (s_pac is not None and not s_offline)
        reconexion = (growatt_offline_prev and g_online) or (solis_offline_prev and s_online)
        if (g_online or s_online) and (reconexion or (time.time() - ultimo_backfill_ts > 1800)):
            ultimo_backfill_ts = time.time()
            signal.alarm(API_HARD_TIMEOUT)
            try:
                recuperar_huecos_intradia(hoy_local, g_online, s_online)
            finally:
                signal.alarm(0)

        growatt_offline_prev = g_offline
        solis_offline_prev = s_offline
    else:
        print("Ambos inversores fallaron al consultar sus APIs, no se guardaran datos en este ciclo.", flush=True)

    try:
        evaluar_salud_y_alertas(ahora_local, g_pac, g_today, g_offline, s_pac, s_today, s_offline, db_ok, total_kwh)
    except Exception as e:
        print(f"[Monitor Alertas Error] {type(e).__name__}", flush=True)

    if ahora_local.hour >= HORA_REPORTE_DIARIO:
        try:
            verificar_y_enviar_reporte_diario(ahora_local, hoy_local, total_w, hay_lectura)
        except Exception as e:
            print(f"[Reporte Diario Error] {type(e).__name__}", flush=True)

    ultimo_latido = time.time()

if __name__ == "__main__":
    validar_configuracion()
    print("[PostgreSQL] Verificando tablas...", flush=True)
    print("Iniciando hilo watchdog de seguridad...", flush=True)
    hilo_wd = threading.Thread(target=vigilar_proceso, daemon=True)
    hilo_wd.start()
    print("Iniciando servicio de recoleccion continua + Bot Discord (intervalo: 5 minutos)...", flush=True)
    while True:
        try:
            ejecutar_ciclo()
        except Exception as e:
            print(f"[Error Ciclo] Excepcion no controlada en ciclo: {type(e).__name__}", flush=True)
        ultimo_latido = time.time()
        time.sleep(300)
