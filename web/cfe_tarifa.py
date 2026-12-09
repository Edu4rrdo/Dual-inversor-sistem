"""Motor de cálculo de Tarifa CFE 1CNO (Veracruz) y almacenamiento de tarifas en PostgreSQL."""

from __future__ import annotations

from typing import Dict, List, Optional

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
                   precio_intermedio_2, precio_excedente, iva_porcentaje, fuente,
                   TO_CHAR(actualizado_en AT TIME ZONE 'UTC' - interval '6 hours', 'YYYY-MM-DD HH24:MI') AS act_local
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
            "actualizado_en": None,
        }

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
            "actualizado_en": row.get("act_local"),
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
        "actualizado_en": str(row[9]) if row[9] else None,
    }


def _desglosar_factura_cfe(kwh: float, dias_lapso: int, tarifa: dict) -> Dict[str, object]:
    """Desglosa consumo, subtotal y total con IVA 16% por cada escalón de Tarifa 1CNO."""
    claves = ("basico", "intermedio_1", "intermedio_2", "excedente")
    precios = (
        float(tarifa["precio_basico"]),
        float(tarifa["precio_intermedio_1"]),
        float(tarifa["precio_intermedio_2"]),
        float(tarifa["precio_excedente"]),
    )
    iva = float(tarifa.get("iva", DEFAULT_IVA))
    bloques = {k: {"kwh": 0.0, "subtotal": 0.0} for k in claves}

    if kwh <= 0:
        return {"bloques": bloques, "subtotal": 0.0, "total_mxn": 0.0}

    factor_dias = max(int(dias_lapso), 1) / 60.0
    if tarifa["es_verano"]:
        limites = [300.0 * factor_dias, 300.0 * factor_dias, 300.0 * factor_dias]
    else:
        limites = [150.0 * factor_dias, 125.0 * factor_dias, 275.0 * factor_dias]

    restante = float(kwh)
    subtotal = 0.0
    for i, limite in enumerate(limites):
        if restante <= 0:
            break
        bloque_kwh = min(restante, limite)
        bloque_sub = bloque_kwh * precios[i]
        bloques[claves[i]] = {"kwh": bloque_kwh, "subtotal": bloque_sub}
        subtotal += bloque_sub
        restante -= bloque_kwh

    if restante > 0:
        exc_sub = restante * precios[3]
        bloques["excedente"] = {"kwh": restante, "subtotal": exc_sub}
        subtotal += exc_sub

    return {
        "bloques": bloques,
        "subtotal": subtotal,
        "total_mxn": round(subtotal * (1.0 + iva), 2),
    }


def calcular_factura_cfe(kwh: float, dias_lapso: int, tarifa: dict) -> float:
    """Calcula el importe estimado en MXN (con IVA 16%) para un consumo dado en Tarifa 1CNO."""
    return float(_desglosar_factura_cfe(kwh, dias_lapso, tarifa)["total_mxn"])


def calcular_ahorro_solar_lapso(
    kwh_generados_solar: float,
    kwh_consumidos_red: float,
    dias_lapso: int,
    tarifa: dict,
) -> Dict[str, object]:
    """Calcula el ahorro real marginal comparando el recibo sin paneles vs. con paneles."""
    gen = max(0.0, float(kwh_generados_solar or 0.0))
    red = max(0.0, float(kwh_consumidos_red or 0.0))
    dias = max(int(dias_lapso), 1)
    iva = float(tarifa.get("iva", DEFAULT_IVA))
    es_verano = bool(tarifa.get("es_verano", False))

    sin_paneles = _desglosar_factura_cfe(red + gen, dias, tarifa)
    con_paneles = _desglosar_factura_cfe(red, dias, tarifa)
    costo_sin_paneles = float(sin_paneles["total_mxn"])
    costo_con_paneles = float(con_paneles["total_mxn"])
    ahorro_mxn = round(costo_sin_paneles - costo_con_paneles, 2)
    tarifa_efectiva = round(ahorro_mxn / gen, 2) if gen > 0 else 0.0

    p_bas = float(tarifa["precio_basico"])
    p_i1 = float(tarifa["precio_intermedio_1"])
    p_i2 = float(tarifa["precio_intermedio_2"])
    p_exc = float(tarifa["precio_excedente"])

    desglose_crudo = []
    etiquetas = (
        ("basico", "Básico", p_bas),
        ("intermedio_1", "Intermedio Bajo" if es_verano else "Intermedio", p_i1),
        ("intermedio_2", "Intermedio Alto" if es_verano else "Intermedio", p_i2),
        ("excedente", "Excedente", p_exc),
    )
    for key, nombre, precio_u in etiquetas:
        d_kwh = sin_paneles["bloques"][key]["kwh"] - con_paneles["bloques"][key]["kwh"]
        d_sub = sin_paneles["bloques"][key]["subtotal"] - con_paneles["bloques"][key]["subtotal"]
        if d_kwh > 0.005:
            desglose_crudo.append(
                {
                    "key": key,
                    "nombre": nombre,
                    "kwh": round(d_kwh, 2),
                    "precio_sin_iva": round(precio_u, 4),
                    "precio_con_iva": round(precio_u * (1.0 + iva), 3),
                    "ahorro_mxn": round(d_sub * (1.0 + iva), 2),
                }
            )

    # En Fuera de Verano CFE suele publicar una sola cuota "Consumo intermedio"
    desglose_ahorro: List[Dict[str, object]] = []
    for item in desglose_crudo:
        if (
            not es_verano
            and item["key"] == "intermedio_2"
            and desglose_ahorro
            and desglose_ahorro[-1]["key"] == "intermedio_1"
            and p_i1 == p_i2
        ):
            prev = desglose_ahorro[-1]
            prev["kwh"] = round(float(prev["kwh"]) + float(item["kwh"]), 2)
            prev["ahorro_mxn"] = round(float(prev["ahorro_mxn"]) + float(item["ahorro_mxn"]), 2)
        else:
            desglose_ahorro.append(item)

    return {
        "ahorro_mxn": ahorro_mxn,
        "tarifa_efectiva_kwh": tarifa_efectiva,
        "temporada": "VERANO" if es_verano else "FUERA_DE_VERANO",
        "temporada_label": "Verano" if es_verano else "Fuera Verano",
        "es_verano": es_verano,
        "dias_lapso": dias,
        "kwh_solar": round(gen, 2),
        "kwh_red_base": round(red, 1),
        "costo_sin_paneles_mxn": costo_sin_paneles,
        "costo_con_paneles_mxn": costo_con_paneles,
        "precio_excedente_con_iva": round(p_exc * (1.0 + iva), 2),
        "tarifa_anio": tarifa.get("anio"),
        "tarifa_mes": tarifa.get("mes"),
        "tarifa_fuente": tarifa.get("fuente", "CFE_SCRAPER"),
        "actualizado_en": tarifa.get("actualizado_en"),
        "cuotas": {
            "basico": p_bas,
            "intermedio_1": p_i1,
            "intermedio_2": p_i2,
            "excedente": p_exc,
            "iva": iva,
        },
        "cuotas_con_iva": {
            "basico": round(p_bas * (1.0 + iva), 3),
            "intermedio_1": round(p_i1 * (1.0 + iva), 3),
            "intermedio_2": round(p_i2 * (1.0 + iva), 3),
            "excedente": round(p_exc * (1.0 + iva), 3),
        },
        "desglose_ahorro": desglose_ahorro,
    }


def calcular_ahorro_solar_rango_diario(
    daily_rows: List[dict],
    tarifas_por_mes: Dict[tuple, dict],
    tarifa_fallback: dict,
    dias_fallback: int = 1,
    consumo_red_diario: float = DEFAULT_CONSUMO_RED_DIARIO_KWH,
) -> Dict[str, object]:
    """
    Calcula el ahorro real separando los meses/días de Verano (Abr–Sep) y Fuera de Verano (Oct–Mar).
    Aplica a cada mes sus cuotas oficiales de CFE y luego suma ambos tramos.
    """
    if not daily_rows:
        base = calcular_ahorro_solar_lapso(
            0.0,
            consumo_red_diario * max(int(dias_fallback), 1),
            max(int(dias_fallback), 1),
            tarifa_fallback,
        )
        base["es_mixto"] = False
        base["por_temporada"] = None
        return base

    # Agrupar generación diaria dentro del rango por (año, mes)
    mensual: Dict[tuple, Dict[str, object]] = {}
    for row in daily_rows:
        dia_val = row["dia"]
        clave = (int(dia_val.year), int(dia_val.month))
        if clave not in mensual:
            mensual[clave] = {"dias": 0, "kwh": 0.0}
        mensual[clave]["dias"] = int(mensual[clave]["dias"]) + 1
        mensual[clave]["kwh"] = float(mensual[clave]["kwh"]) + float(row["total_kwh"] or 0.0)

    def _nuevo_bucket(es_ver: bool) -> Dict[str, object]:
        return {
            "es_verano": es_ver,
            "temporada": "VERANO" if es_ver else "FUERA_DE_VERANO",
            "temporada_label": "Verano" if es_ver else "Fuera Verano",
            "dias": 0,
            "kwh_solar": 0.0,
            "kwh_red_base": 0.0,
            "costo_sin_paneles_mxn": 0.0,
            "costo_con_paneles_mxn": 0.0,
            "ahorro_mxn": 0.0,
            "meses": [],
            "tarifa_ref": None,
            "bloques_map": {},
        }

    buckets = {"verano": _nuevo_bucket(True), "fuera_verano": _nuevo_bucket(False)}

    for (yr, mo) in sorted(mensual.keys()):
        m_info = mensual[(yr, mo)]
        m_dias = int(m_info["dias"])
        m_kwh = float(m_info["kwh"])
        tar = tarifas_por_mes.get((yr, mo), tarifa_fallback)
        res_m = calcular_ahorro_solar_lapso(
            m_kwh, consumo_red_diario * m_dias, m_dias, tar
        )

        b_key = "verano" if res_m["es_verano"] else "fuera_verano"
        b = buckets[b_key]
        b["dias"] = int(b["dias"]) + m_dias
        b["kwh_solar"] = float(b["kwh_solar"]) + float(res_m["kwh_solar"])
        b["kwh_red_base"] = float(b["kwh_red_base"]) + float(res_m["kwh_red_base"])
        b["costo_sin_paneles_mxn"] = float(b["costo_sin_paneles_mxn"]) + float(res_m["costo_sin_paneles_mxn"])
        b["costo_con_paneles_mxn"] = float(b["costo_con_paneles_mxn"]) + float(res_m["costo_con_paneles_mxn"])
        b["ahorro_mxn"] = float(b["ahorro_mxn"]) + float(res_m["ahorro_mxn"])
        b["meses"].append(f"{yr}-{mo:02d}")
        b["tarifa_ref"] = res_m

        b_map = b["bloques_map"]
        for item in res_m["desglose_ahorro"]:
            nombre = str(item["nombre"])
            if nombre not in b_map:
                b_map[nombre] = {"nombre": nombre, "kwh": 0.0, "ahorro_mxn": 0.0}
            b_map[nombre]["kwh"] += float(item["kwh"])
            b_map[nombre]["ahorro_mxn"] += float(item["ahorro_mxn"])

    def _finalizar_bucket(b: Dict[str, object]) -> Optional[Dict[str, object]]:
        if int(b["dias"]) == 0:
            return None
        kwh_s = round(float(b["kwh_solar"]), 2)
        aho = round(float(b["ahorro_mxn"]), 2)
        tar_eff = round(aho / kwh_s, 2) if kwh_s > 0 else 0.0
        ref = b["tarifa_ref"] or {}
        desglose = []
        for item in b["bloques_map"].values():
            ik = round(float(item["kwh"]), 2)
            ia = round(float(item["ahorro_mxn"]), 2)
            if ik > 0:
                desglose.append(
                    {
                        "nombre": item["nombre"],
                        "kwh": ik,
                        "precio_con_iva": round(ia / ik, 3),
                        "ahorro_mxn": ia,
                    }
                )
        return {
            "es_verano": bool(b["es_verano"]),
            "temporada": b["temporada"],
            "temporada_label": b["temporada_label"],
            "dias": int(b["dias"]),
            "meses": b["meses"],
            "kwh_solar": kwh_s,
            "kwh_red_base": round(float(b["kwh_red_base"]), 1),
            "costo_sin_paneles_mxn": round(float(b["costo_sin_paneles_mxn"]), 2),
            "costo_con_paneles_mxn": round(float(b["costo_con_paneles_mxn"]), 2),
            "ahorro_mxn": aho,
            "tarifa_efectiva_kwh": tar_eff,
            "tarifa_anio": ref.get("tarifa_anio"),
            "tarifa_mes": ref.get("tarifa_mes"),
            "tarifa_fuente": ref.get("tarifa_fuente", "CFE_SCRAPER"),
            "actualizado_en": ref.get("actualizado_en"),
            "cuotas": ref.get("cuotas"),
            "cuotas_con_iva": ref.get("cuotas_con_iva"),
            "desglose_ahorro": desglose,
        }

    ver_out = _finalizar_bucket(buckets["verano"])
    inv_out = _finalizar_bucket(buckets["fuera_verano"])
    es_mixto = ver_out is not None and inv_out is not None

    if not es_mixto:
        unico = ver_out or inv_out
        assert unico is not None
        return {
            "ahorro_mxn": unico["ahorro_mxn"],
            "tarifa_efectiva_kwh": unico["tarifa_efectiva_kwh"],
            "temporada": unico["temporada"],
            "temporada_label": unico["temporada_label"],
            "es_verano": unico["es_verano"],
            "es_mixto": False,
            "dias_lapso": unico["dias"],
            "kwh_solar": unico["kwh_solar"],
            "kwh_red_base": unico["kwh_red_base"],
            "costo_sin_paneles_mxn": unico["costo_sin_paneles_mxn"],
            "costo_con_paneles_mxn": unico["costo_con_paneles_mxn"],
            "precio_excedente_con_iva": round(float(unico["cuotas_con_iva"]["excedente"]), 2),
            "tarifa_anio": unico["tarifa_anio"],
            "tarifa_mes": unico["tarifa_mes"],
            "tarifa_fuente": unico["tarifa_fuente"],
            "actualizado_en": unico["actualizado_en"],
            "cuotas": unico["cuotas"],
            "cuotas_con_iva": unico["cuotas_con_iva"],
            "desglose_ahorro": unico["desglose_ahorro"],
            "por_temporada": {"verano": ver_out, "fuera_verano": inv_out},
        }

    assert ver_out is not None and inv_out is not None
    total_kwh = round(float(ver_out["kwh_solar"]) + float(inv_out["kwh_solar"]), 2)
    total_aho = round(float(ver_out["ahorro_mxn"]) + float(inv_out["ahorro_mxn"]), 2)
    total_eff = round(total_aho / total_kwh, 2) if total_kwh > 0 else 0.0

    desglose_mixto = [
        {**b, "nombre": f"Verano · {b['nombre']}"} for b in ver_out["desglose_ahorro"]
    ] + [
        {**b, "nombre": f"Fuera Verano · {b['nombre']}"} for b in inv_out["desglose_ahorro"]
    ]

    return {
        "ahorro_mxn": total_aho,
        "tarifa_efectiva_kwh": total_eff,
        "temporada": "MIXTA",
        "temporada_label": "Verano + Fuera Verano",
        "es_verano": False,
        "es_mixto": True,
        "dias_lapso": int(ver_out["dias"]) + int(inv_out["dias"]),
        "kwh_solar": total_kwh,
        "kwh_red_base": round(float(ver_out["kwh_red_base"]) + float(inv_out["kwh_red_base"]), 1),
        "costo_sin_paneles_mxn": round(float(ver_out["costo_sin_paneles_mxn"]) + float(inv_out["costo_sin_paneles_mxn"]), 2),
        "costo_con_paneles_mxn": round(float(ver_out["costo_con_paneles_mxn"]) + float(inv_out["costo_con_paneles_mxn"]), 2),
        "precio_excedente_con_iva": round(float(inv_out["cuotas_con_iva"]["excedente"]), 2),
        "tarifa_anio": inv_out["tarifa_anio"],
        "tarifa_mes": inv_out["tarifa_mes"],
        "tarifa_fuente": inv_out["tarifa_fuente"],
        "actualizado_en": inv_out["actualizado_en"],
        "cuotas": inv_out["cuotas"],
        "cuotas_con_iva": inv_out["cuotas_con_iva"],
        "desglose_ahorro": desglose_mixto,
        "por_temporada": {"verano": ver_out, "fuera_verano": inv_out},
    }
