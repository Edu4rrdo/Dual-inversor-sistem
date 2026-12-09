"""Motor de cálculo de Tarifa CFE 1CNO (Veracruz) y almacenamiento de tarifas en PostgreSQL."""

from __future__ import annotations

from typing import Dict

DEFAULT_IVA = 0.16
DEFAULT_CONSUMO_RED_DIARIO_KWH = 11.6


def es_temporada_verano(mes: int) -> bool:
    """En Veracruz (Tarifa 1C inicio en abril), verano comprende de abril (4) a septiembre (9)."""
    return 4 <= int(mes) <= 9


def ensure_tarifas_table(conn) -> None:
    """Crea la tabla `tarifas_cfe_1c` si no existe e inserta registros semilla reales."""
    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS tarifas_cfe_1c (
                id SERIAL PRIMARY KEY,
                anio INT NOT NULL,
                mes INT NOT NULL CHECK (mes BETWEEN 1 AND 12),
                es_verano BOOLEAN NOT NULL,
                precio_basico NUMERIC(10, 4) NOT NULL,
                precio_intermedio_1 NUMERIC(10, 4) NOT NULL,
                precio_intermedio_2 NUMERIC(10, 4) NOT NULL,
                precio_excedente NUMERIC(10, 4) NOT NULL,
                iva_porcentaje NUMERIC(5, 4) NOT NULL DEFAULT 0.1600,
                fuente VARCHAR(50) NOT NULL DEFAULT 'CFE_SCRAPER',
                actualizado_en TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE (anio, mes)
            );
            """
        )
        cur.execute(
            """
            INSERT INTO tarifas_cfe_1c (
                anio, mes, es_verano, precio_basico, precio_intermedio_1, precio_intermedio_2, precio_excedente, fuente
            ) VALUES
                (2026, 9,  TRUE,  1.0160, 1.1790, 1.5150, 4.0410, 'FALLBACK_SEED'),
                (2026, 11, FALSE, 1.1400, 1.3850, 1.2520, 4.0410, 'FALLBACK_SEED')
            ON CONFLICT (anio, mes) DO NOTHING;
            """
        )


def obtener_tarifa_vigente(conn, anio: int, mes: int) -> Dict[str, object]:
    """Obtiene la tarifa del mes solicitado o la más reciente disponible en la BD (priorizando temporada)."""
    verano = es_temporada_verano(mes)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT anio, mes, es_verano, precio_basico, precio_intermedio_1,
                   precio_intermedio_2, precio_excedente, iva_porcentaje, fuente
            FROM tarifas_cfe_1c
            ORDER BY (anio = %s AND mes = %s) DESC, (es_verano = %s) DESC, anio DESC, mes DESC
            LIMIT 1;
            """,
            (int(anio), int(mes), verano),
        )
        row = cur.fetchone()

    if not row:
        return {
            "anio": int(anio),
            "mes": int(mes),
            "es_verano": verano,
            "precio_basico": 1.0160 if verano else 1.1400,
            "precio_intermedio_1": 1.1790 if verano else 1.3850,
            "precio_intermedio_2": 1.5150 if verano else 1.2520,
            "precio_excedente": 4.0410,
            "iva": DEFAULT_IVA,
            "fuente": "MEMORY_FALLBACK",
        }

    # Soporta tanto cursor tupla estándar como RealDictCursor si llegara a usarse
    if isinstance(row, dict):
        return {
            "anio": int(row["anio"]),
            "mes": int(row["mes"]),
            "es_verano": bool(row["es_verano"]),
            "precio_basico": float(row["precio_basico"]),
            "precio_intermedio_1": float(row["precio_intermedio_1"]),
            "precio_intermedio_2": float(row["precio_intermedio_2"]),
            "precio_excedente": float(row["precio_excedente"]),
            "iva": float(row["iva_porcentaje"]),
            "fuente": str(row["fuente"]),
        }

    return {
        "anio": int(row[0]),
        "mes": int(row[1]),
        "es_verano": bool(row[2]),
        "precio_basico": float(row[3]),
        "precio_intermedio_1": float(row[4]),
        "precio_intermedio_2": float(row[5]),
        "precio_excedente": float(row[6]),
        "iva": float(row[7]),
        "fuente": str(row[8]),
    }


def calcular_factura_cfe(kwh: float, dias_lapso: int, tarifa: dict) -> float:
    """Calcula el importe estimado en MXN (con IVA 16%) para un consumo dado en Tarifa 1CNO."""
    if kwh <= 0:
        return 0.0

    factor_dias = max(int(dias_lapso), 1) / 60.0

    if tarifa["es_verano"]:
        limites = [300.0 * factor_dias, 300.0 * factor_dias, 300.0 * factor_dias]
    else:
        limites = [150.0 * factor_dias, 125.0 * factor_dias, 275.0 * factor_dias]

    precios = [
        float(tarifa["precio_basico"]),
        float(tarifa["precio_intermedio_1"]),
        float(tarifa["precio_intermedio_2"]),
        float(tarifa["precio_excedente"]),
    ]

    restante = float(kwh)
    subtotal = 0.0

    for i, limite in enumerate(limites):
        bloque = min(restante, limite)
        subtotal += bloque * precios[i]
        restante -= bloque
        if restante <= 0:
            break

    if restante > 0:
        subtotal += restante * precios[3]

    iva = float(tarifa.get("iva", DEFAULT_IVA))
    return round(subtotal * (1.0 + iva), 2)


def calcular_ahorro_solar_lapso(
    kwh_generados_solar: float,
    kwh_consumidos_red: float,
    dias_lapso: int,
    tarifa: dict,
) -> Dict[str, object]:
    """Calcula el ahorro real marginal comparando el recibo sin paneles vs. con paneles."""
    gen = max(0.0, float(kwh_generados_solar or 0.0))
    red = max(0.0, float(kwh_consumidos_red or 0.0))
    iva = float(tarifa.get("iva", DEFAULT_IVA))

    costo_sin_paneles = calcular_factura_cfe(red + gen, dias_lapso, tarifa)
    costo_con_paneles = calcular_factura_cfe(red, dias_lapso, tarifa)
    ahorro_mxn = round(costo_sin_paneles - costo_con_paneles, 2)
    tarifa_efectiva = round(ahorro_mxn / gen, 2) if gen > 0 else 0.0

    es_verano = bool(tarifa.get("es_verano", False))
    return {
        "ahorro_mxn": ahorro_mxn,
        "tarifa_efectiva_kwh": tarifa_efectiva,
        "temporada": "VERANO" if es_verano else "FUERA_DE_VERANO",
        "temporada_label": "Verano" if es_verano else "Fuera Verano",
        "precio_excedente_con_iva": round(float(tarifa["precio_excedente"]) * (1.0 + iva), 2),
        "tarifa_anio": tarifa.get("anio"),
        "tarifa_mes": tarifa.get("mes"),
        "tarifa_fuente": tarifa.get("fuente", "CFE_SCRAPER"),
        "cuotas": {
            "basico": float(tarifa["precio_basico"]),
            "intermedio_1": float(tarifa["precio_intermedio_1"]),
            "intermedio_2": float(tarifa["precio_intermedio_2"]),
            "excedente": float(tarifa["precio_excedente"]),
            "iva": iva,
        },
    }
