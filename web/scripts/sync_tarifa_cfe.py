"""Scraper oficial de Tarifa CFE 1C (Veracruz, inicio verano abril) con respaldo automático."""

from __future__ import annotations

import argparse
import html as html_lib
import http.cookiejar
import os
import re
import ssl
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Optional

import psycopg2

# Permite importar cfe_tarifa tanto si se ejecuta como /app/scripts/sync_tarifa_cfe.py como en dev local
_THIS_DIR = Path(__file__).resolve().parent
_WEB_DIR = _THIS_DIR.parent
if str(_WEB_DIR) not in sys.path:
    sys.path.insert(0, str(_WEB_DIR))

from cfe_tarifa import ensure_tarifas_table, es_temporada_verano  # noqa: E402

URL_CFE_1C = "https://app.cfe.mx/aplicaciones/ccfe/tarifas/TarifasCRECasa/Tarifas/Tarifa1C.aspx"

MESES_ES = [
    "ENERO",
    "FEBRERO",
    "MARZO",
    "ABRIL",
    "MAYO",
    "JUNIO",
    "JULIO",
    "AGOSTO",
    "SEPTIEMBRE",
    "OCTUBRE",
    "NOVIEMBRE",
    "DICIEMBRE",
]


def _load_env_fallback() -> None:
    """Carga variables desde .env si aún no están en os.environ (útil fuera de Docker)."""
    for candidate in (_WEB_DIR.parent / ".env", _WEB_DIR / ".env"):
        if not candidate.is_file():
            continue
        for raw_line in candidate.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v
        break


def _open_db_connection():
    _load_env_fallback()
    db_url = os.environ.get("DATABASE_URL", "").strip()
    if db_url:
        return psycopg2.connect(db_url, connect_timeout=10)
    return psycopg2.connect(
        host=os.environ.get("DB_HOST", "postgres"),
        port=int(os.environ.get("DB_PORT", "5432")),
        database=os.environ.get("POSTGRES_DB", "solar_db"),
        user=os.environ.get("POSTGRES_USER", "solar_user"),
        password=os.environ.get("POSTGRES_PASSWORD", ""),
        connect_timeout=10,
    )


def _extract_hidden_fields(page_html: str) -> Dict[str, str]:
    fields: Dict[str, str] = {}
    for m in re.finditer(r'<input[^>]+type="hidden"[^>]*>', page_html, re.I):
        tag = m.group(0)
        nm = re.search(r'name="([^"]+)"', tag, re.I)
        vl = re.search(r'value="([^"]*)"', tag, re.I)
        if nm:
            fields[nm.group(1)] = html_lib.unescape(vl.group(1)) if vl else ""
    return fields


def _build_opener(relaxed_ssl: bool = False):
    cj = http.cookiejar.CookieJar()
    if relaxed_ssl:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    else:
        ctx = ssl.create_default_context()
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ctx),
        urllib.request.HTTPCookieProcessor(cj),
    )


def _post_aspnet(opener, page_html: str, target: str, extra: Dict[str, str], timeout: int) -> str:
    fields = _extract_hidden_fields(page_html)
    fields["__EVENTTARGET"] = target
    fields["__EVENTARGUMENT"] = ""
    fields["__LASTFOCUS"] = ""
    fields.update(extra)
    body = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(
        URL_CFE_1C,
        data=body,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": URL_CFE_1C,
        },
    )
    return opener.open(req, timeout=timeout).read().decode("utf-8", errors="replace")


def _selected_option_value(page_html: str, select_name: str) -> Optional[str]:
    m = re.search(
        rf'<select[^>]+name="{re.escape(select_name)}"[^>]*>(.*?)</select>',
        page_html,
        re.S | re.I,
    )
    if not m:
        return None
    sel_opt = re.search(r'<option[^>]*selected="selected"[^>]*value="([^"]*)"', m.group(1), re.I)
    if sel_opt:
        return sel_opt.group(1)
    first_opt = re.search(r'<option[^>]*value="([^"]*)"', m.group(1), re.I)
    return first_opt.group(1) if first_opt else None


def _buscar_precio(texto: str, *patrones: str) -> float:
    for patron in patrones:
        match = re.search(patron, texto, re.IGNORECASE)
        if match:
            valor = float(match.group(1))
            if not (0.50 <= valor <= 10.00):
                raise ValueError(f"Valor fuera de rango (0.50-10.00) para '{patron}': {valor}")
            return valor
    raise ValueError(f"No se encontró patrón válido en la tabla de CFE: {patrones[0]}")


def _scrape_html_cfe(anio: int, mes: int, timeout: int, relaxed_ssl: bool) -> str:
    opener = _build_opener(relaxed_ssl=relaxed_ssl)
    get_req = urllib.request.Request(
        URL_CFE_1C,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
        },
    )
    page_html = opener.open(get_req, timeout=timeout).read().decode("utf-8", errors="replace")

    # 0. Seleccionar año si difiere del valor seleccionado por defecto
    anio_sel = _selected_option_value(page_html, "ctl00$ContentPlaceHolder1$Fecha$ddAnio")
    if anio_sel != str(anio):
        page_html = _post_aspnet(
            opener,
            page_html,
            "ctl00$ContentPlaceHolder1$Fecha$ddAnio",
            {
                "ctl00$ContentPlaceHolder1$Fecha$ddAnio": str(anio),
                "ctl00$ContentPlaceHolder1$MesVerano1$ddMesVerano": "0",
                "ctl00$ContentPlaceHolder1$MesVerano2$ddMesConsulta": "0",
            },
            timeout,
        )

    # 1. Mes en que comienza el verano en Veracruz = ABRIL (value="4")
    page_html = _post_aspnet(
        opener,
        page_html,
        "ctl00$ContentPlaceHolder1$MesVerano1$ddMesVerano",
        {
            "ctl00$ContentPlaceHolder1$Fecha$ddAnio": str(anio),
            "ctl00$ContentPlaceHolder1$MesVerano1$ddMesVerano": "4",
            "ctl00$ContentPlaceHolder1$MesVerano2$ddMesConsulta": "0",
        },
        timeout,
    )

    # 2. Mes de consulta (1..12)
    page_html = _post_aspnet(
        opener,
        page_html,
        "ctl00$ContentPlaceHolder1$MesVerano2$ddMesConsulta",
        {
            "ctl00$ContentPlaceHolder1$Fecha$ddAnio": str(anio),
            "ctl00$ContentPlaceHolder1$MesVerano1$ddMesVerano": "4",
            "ctl00$ContentPlaceHolder1$MesVerano2$ddMesConsulta": str(mes),
        },
        timeout,
    )
    return page_html


def extraer_cuotas_cfe(anio: int, mes: int, timeout: int = 25) -> Dict[str, object]:
    """Extrae las cuotas oficiales de Tarifa 1C (Veracruz, inicio de verano abril) desde CFE."""
    if not (1 <= int(mes) <= 12):
        raise ValueError(f"Mes inválido: {mes}")

    try:
        page_html = _scrape_html_cfe(anio, mes, timeout=timeout, relaxed_ssl=False)
    except Exception as exc:
        # app.cfe.mx frecuentemente omite certificado intermedio en Linux; reintentar con SSL relajado
        if "CERTIFICATE_VERIFY_FAILED" in str(exc) or isinstance(exc, ssl.SSLError):
            page_html = _scrape_html_cfe(anio, mes, timeout=timeout, relaxed_ssl=True)
        else:
            raise

    filas = []
    for m in re.finditer(r"<tr[^>]*>(.*?)</tr>", page_html, re.S | re.I):
        txt = html_lib.unescape(re.sub(r"<[^>]+>", " ", m.group(1)))
        txt = re.sub(r"\s+", " ", txt).strip()
        if txt:
            filas.append(txt)

    texto_completo = "\n".join(filas)

    basico = _buscar_precio(
        texto_completo,
        r"consumo\s+b[aá]sico[^\d]*(\d+\.\d+)",
        r"b[aá]sico[^\d]*(\d+\.\d+)",
    )
    excedente = _buscar_precio(
        texto_completo,
        r"consumo\s+excedente[^\d]*(\d+\.\d+)",
        r"excedente[^\d]*(\d+\.\d+)",
    )

    try:
        intermedio_1 = _buscar_precio(
            texto_completo,
            r"consumo\s+intermedio\s*(?:bajo|1)[^\d]*(\d+\.\d+)",
            r"intermedio\s*(?:bajo|1)[^\d]*(\d+\.\d+)",
        )
        intermedio_2 = _buscar_precio(
            texto_completo,
            r"consumo\s+intermedio\s*(?:alto|2)[^\d]*(\d+\.\d+)",
            r"intermedio\s*(?:alto|2)[^\d]*(\d+\.\d+)",
        )
    except ValueError:
        # En temporada fuera de verano CFE publica un solo bloque "Consumo intermedio"
        intermedio_unico = _buscar_precio(
            texto_completo,
            r"consumo\s+intermedio[^\d]*(\d+\.\d+)",
            r"intermedio[^\d]*(\d+\.\d+)",
        )
        intermedio_1 = intermedio_unico
        intermedio_2 = intermedio_unico

    es_verano = es_temporada_verano(mes)
    return {
        "anio": int(anio),
        "mes": int(mes),
        "mes_nombre": MESES_ES[int(mes) - 1],
        "es_verano": es_verano,
        "precio_basico": basico,
        "precio_intermedio_1": intermedio_1,
        "precio_intermedio_2": intermedio_2,
        "precio_excedente": excedente,
    }


def guardar_tarifa_db(datos: Dict[str, object], conn=None) -> None:
    """Hace UPSERT de la tarifa extraída en PostgreSQL (`tarifas_cfe_1c`)."""
    own_conn = conn is None
    if own_conn:
        conn = _open_db_connection()
    try:
        ensure_tarifas_table(conn)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO tarifas_cfe_1c (
                    anio, mes, es_verano,
                    precio_basico, precio_intermedio_1, precio_intermedio_2, precio_excedente,
                    fuente, actualizado_en
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'CFE_SCRAPER', NOW())
                ON CONFLICT (anio, mes) DO UPDATE SET
                    es_verano = EXCLUDED.es_verano,
                    precio_basico = EXCLUDED.precio_basico,
                    precio_intermedio_1 = EXCLUDED.precio_intermedio_1,
                    precio_intermedio_2 = EXCLUDED.precio_intermedio_2,
                    precio_excedente = EXCLUDED.precio_excedente,
                    fuente = 'CFE_SCRAPER',
                    actualizado_en = NOW();
                """,
                (
                    int(datos["anio"]),
                    int(datos["mes"]),
                    bool(datos["es_verano"]),
                    float(datos["precio_basico"]),
                    float(datos["precio_intermedio_1"]),
                    float(datos["precio_intermedio_2"]),
                    float(datos["precio_excedente"]),
                ),
            )
        conn.commit()
    finally:
        if own_conn:
            conn.close()


def sync_mes(anio: int, mes: int, conn=None) -> Optional[Dict[str, object]]:
    """Sincroniza un año/mes concreto con CFE; en caso de fallo imprime warning y no rompe."""
    try:
        datos = extraer_cuotas_cfe(anio, mes)
        guardar_tarifa_db(datos, conn=conn)
        print(f"[OK] Tarifa CFE 1C sincronizada para {anio}-{mes:02d}: {datos}")
        return datos
    except Exception as exc:
        print(f"[WARN] Falló scraping de CFE para {anio}-{mes:02d} ({exc}). Se usará el último registro en PostgreSQL.")
        return None


def sync_mes_actual(conn=None) -> Optional[Dict[str, object]]:
    ahora = datetime.utcnow() - timedelta(hours=6)
    return sync_mes(ahora.year, ahora.month, conn=conn)


def main() -> int:
    parser = argparse.ArgumentParser(description="Sincroniza Tarifa CFE 1CNO (Veracruz) hacia PostgreSQL.")
    parser.add_argument("--anio", type=int, help="Año a consultar (ej. 2026)")
    parser.add_argument("--mes", type=int, help="Mes a consultar (1-12)")
    parser.add_argument("--backfill-anio", type=int, help="Sincroniza todos los meses del año indicado hasta el mes actual")
    args = parser.parse_args()

    ahora = datetime.utcnow() - timedelta(hours=6)

    if args.backfill_anio:
        tope_mes = ahora.month if args.backfill_anio == ahora.year else 12
        for m in range(1, tope_mes + 1):
            sync_mes(args.backfill_anio, m)
        return 0

    if args.anio and args.mes:
        sync_mes(args.anio, args.mes)
        return 0

    sync_mes_actual()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
