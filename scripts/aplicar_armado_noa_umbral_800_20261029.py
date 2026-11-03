"""Set NOA Armado to an 800-bulto group target, rebalance its current pool, and refresh the deck.

The update is scoped to NOA Armado parameters and its five individual levels.
The August–September group and individual caches are recalculated once with
the calibrated values. A compact audit of the prior parameters is saved before
the transaction so the scenario can be restored and recalculated if needed.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import routers.estudio_premios_productividad as estudio
import generar_informe_gerencial_umbrales as impact
import generar_presentacion_productividad_y_premio_por_funcion as deck
import gerencial_umbrales_compacto as compact

DB = ROOT / "datos" / "laboratorio_premios.db"
PERIOD = ("2026-08-01", "2026-09-30")
START_DB, END_DB = "20260801", "20260930"
BASE_HTML = ROOT / "outputs" / "presentacion_productividad_y_premio_por_funcion_agosto_septiembre_2026_recepcion_secos_etiquetas_20261029.html"
BASE_JSON = BASE_HTML.with_suffix(".json")
OUT_HTML = ROOT / "outputs" / "presentacion_productividad_y_premio_por_funcion_agosto_septiembre_2026_noa_armado_800_v2_20261029.html"
OUT_JSON = OUT_HTML.with_suffix(".json")
AUDIT_JSON = ROOT / "outputs" / "auditoria_armado_noa_umbral_800_v2_20261029.json"

KEY = ("CD-NOA", "ARMADOR", "ARMADO", "6")
GROUP_ROWS = 3
OLD_GROUP = 850.0
NEW_GROUP = 800.0
OLD_GROUP_AWARD = 9900.0
NEW_GROUP_AWARD = 8332.87
OLD_LEVELS = [935, 982, 1080, 1242, 1491]
LEVELS = [880, 924, 1017, 1170, 1404]
LEVEL_AWARDS = {
    1: 7061.35,
    2: 11869.07,
    3: 19080.68,
    4: 31851.22,
    5: 53335.70,
}
OLD_LEVEL_AWARDS = {1: 4700.0, 2: 7900.0, 3: 12700.0, 4: 21200.0, 5: 35500.0}
LEVEL_PCTS = [10.0, 5.0, 10.0, 15.0, 20.0]


async def admin_local(_request):
    return {"role": "admin", "device_status": "approved"}


def parameter_rows(db: sqlite3.Connection) -> list[dict]:
    db.row_factory = sqlite3.Row
    return [dict(row) for row in db.execute(
        """SELECT * FROM lab_parametro_grupal WHERE activo=1 AND sector=?
           AND funcion_legajero=? AND UPPER(TRIM(operacion_medible))=?
           AND CAST(COALESCE(division_madre,'') AS TEXT)=? ORDER BY CAST(turno AS INTEGER),turno""", KEY)]


def scale_rows(db: sqlite3.Connection) -> list[dict]:
    db.row_factory = sqlite3.Row
    return [dict(row) for row in db.execute(
        """SELECT * FROM lab_escala_individual_grupal WHERE activo=1 AND sector=?
           AND funcion_legajero=? AND UPPER(TRIM(operacion_medible))=?
           AND CAST(COALESCE(division_madre,'') AS TEXT)=? ORDER BY CAST(turno AS INTEGER),turno,nivel""", KEY)]


def restore_config(before: dict) -> None:
    db = sqlite3.connect(DB, timeout=60)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN IMMEDIATE")
        for row in before["parametros"]:
            db.execute("""UPDATE lab_parametro_grupal SET uc_por_operario=?,factor_ausentismo=?,premio_grupal=?,
                       updated_at=CURRENT_TIMESTAMP WHERE sector=? AND funcion_legajero=? AND turno=?
                       AND operacion_medible=? AND CAST(COALESCE(division_madre,'') AS TEXT)=?""",
                       (row["uc_por_operario"], row["factor_ausentismo"], row["premio_grupal"],
                        row["sector"], row["funcion_legajero"], row["turno"], row["operacion_medible"], row["division_madre"]))
        for row in before["escalas"]:
            db.execute("""UPDATE lab_escala_individual_grupal SET desde_uc=?,hasta_uc=?,premio=?,pct_sobre_anterior=?,
                       origen=?,updated_at=CURRENT_TIMESTAMP WHERE sector=? AND funcion_legajero=? AND turno=?
                       AND operacion_medible=? AND CAST(COALESCE(division_madre,'') AS TEXT)=? AND nivel=?""",
                       (row["desde_uc"], row["hasta_uc"], row["premio"], row["pct_sobre_anterior"], row["origen"],
                        row["sector"], row["funcion_legajero"], row["turno"], row["operacion_medible"], row["division_madre"], row["nivel"]))
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def apply_parameters(before: dict, execution: str) -> None:
    db = sqlite3.connect(DB, timeout=60)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""INSERT INTO lab_ajuste_umbral_auditoria(ejecucion,tipo,payload_json)
                      VALUES(?,?,?)""",
                   (execution, "noa_armado_800_antes", json.dumps({"parametros": before["parametros"]}, ensure_ascii=False)))
        db.execute("""INSERT INTO lab_ajuste_umbral_auditoria(ejecucion,tipo,payload_json)
                      VALUES(?,?,?)""",
                   (execution, "noa_armado_800_escalas_antes", json.dumps({"escalas": before["escalas"]}, ensure_ascii=False)))
        cur = db.execute("""UPDATE lab_parametro_grupal SET uc_por_operario=?,premio_grupal=?,updated_at=CURRENT_TIMESTAMP
            WHERE activo=1 AND sector=? AND funcion_legajero=? AND UPPER(TRIM(operacion_medible))=?
              AND CAST(COALESCE(division_madre,'') AS TEXT)=?""",
            (NEW_GROUP, NEW_GROUP_AWARD, *KEY))
        if cur.rowcount != GROUP_ROWS:
            raise RuntimeError(f"Esperaba {GROUP_ROWS} parámetros de NOA Armado; actualizados {cur.rowcount}.")
        for level, start in enumerate(LEVELS, 1):
            end = LEVELS[level] if level < 5 else 0
            cur = db.execute("""UPDATE lab_escala_individual_grupal SET desde_uc=?,hasta_uc=?,premio=?,
                pct_sobre_anterior=?,updated_at=CURRENT_TIMESTAMP
                WHERE activo=1 AND sector=? AND funcion_legajero=? AND UPPER(TRIM(operacion_medible))=?
                  AND CAST(COALESCE(division_madre,'') AS TEXT)=? AND nivel=?""",
                (start, end, LEVEL_AWARDS[level], LEVEL_PCTS[level - 1], *KEY, level))
            if cur.rowcount != GROUP_ROWS:
                raise RuntimeError(f"Esperaba {GROUP_ROWS} filas para N{level}; actualizadas {cur.rowcount}.")
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def assert_preconditions(params: list[dict], scales: list[dict]) -> None:
    if len(params) != GROUP_ROWS or len(scales) != GROUP_ROWS * 5:
        raise RuntimeError(f"Configuración inesperada: {len(params)} parámetros, {len(scales)} niveles.")
    if {float(row["uc_por_operario"]) for row in params} != {OLD_GROUP}:
        raise RuntimeError("El umbral actual no es 850 en los tres turnos; no aplico sobre una base distinta.")
    if {float(row["premio_grupal"]) for row in params} != {OLD_GROUP_AWARD}:
        raise RuntimeError("El premio grupal actual no es $9.900 en los tres turnos.")
    for level, old_award in OLD_LEVEL_AWARDS.items():
        rows = [row for row in scales if int(row["nivel"]) == level]
        if len(rows) != GROUP_ROWS or {float(row["premio"]) for row in rows} != {old_award}:
            raise RuntimeError(f"Premios actuales inesperados para N{level}; no aplico sobre una base distinta.")
        if {int(row["desde_uc"]) for row in rows} != {OLD_LEVELS[level - 1]}:
            raise RuntimeError(f"Umbral actual inesperado para N{level}; no aplico sobre una base distinta.")


def budget_projection(db: sqlite3.Connection, actual_cents: int) -> dict:
    cache = db.execute("""SELECT nivel_2_json,nivel_3_json FROM lab_calculo_grupal_cache
        WHERE fecha_desde=? AND fecha_hasta=?""", (START_DB, END_DB)).fetchone()
    if not cache:
        raise RuntimeError("No está disponible el caché grupal para proyectar la bolsa antes de escribir.")
    daily, roster = json.loads(cache[0]), json.loads(cache[1])
    def weekday(date):
        return datetime.strptime(str(date), "%Y%m%d").weekday() < 5
    daily = [r for r in daily if r.get("sector") == "CD-NOA" and
             r.get("funcion_legajero") == "ARMADOR" and r.get("operacion") == "ARMADO" and weekday(r["fecha"])]
    roster = [r for r in roster if r.get("sector") == "CD-NOA" and
              r.get("funcion_legajero") == "ARMADOR" and r.get("operacion") == "ARMADO" and weekday(r["fecha"])]
    winning_shift_days = {(r["fecha"], str(r["turno"])) for r in daily
        if r.get("evaluable") and float(r.get("uc_computables") or 0) >
        float(r.get("nomina_computable") or 0) * NEW_GROUP *
        (1 - float(r.get("factor_ausentismo") or 0) / 100)}
    group_events = sum(1 for r in roster if (r["fecha"], str(r["turno"])) in winning_shift_days
                       and r.get("beneficiario"))
    poly_events = sum(1 for r in roster if r.get("es_polivalencia") and r.get("asistencia") == "Presente")
    level_counts = {level: 0 for level in range(1, 6)}
    for row in roster:
        if not (row.get("aplica_grupo") and row.get("asistencia") == "Presente"):
            continue
        uc = float(row.get("uc_brutas") or 0)
        level = max((index for index, threshold in enumerate(LEVELS, 1) if uc >= threshold), default=0)
        if level:
            level_counts[level] += 1
    projected = ((group_events + poly_events) * round(NEW_GROUP_AWARD * 100) +
                 sum(level_counts[level] * round(LEVEL_AWARDS[level] * 100) for level in range(1, 6)))
    if projected != actual_cents:
        raise RuntimeError(f"Proyección previa no neutra ({projected - actual_cents} centavos); no se aplicaron cambios.")
    return {"turnos_dia_que_superan": len(winning_shift_days), "pagos_grupales": group_events,
            "pagos_polivalencia": poly_events, "eventos_individuales_por_nivel": level_counts,
            "bolsa_proyectada_centavos": projected, "bolsa_actual_centavos": actual_cents}


def profile_for(report: dict) -> dict:
    rows = [p for p in report["perfiles"] if p.get("sector") == "CD-NOA" and
            p.get("funcion") == "ARMADOR" and p.get("operacion") == "ARMADO" and
            p.get("division") == "6"]
    if len(rows) != 1:
        raise RuntimeError(f"Esperaba un perfil NOA Armado en el informe; encontré {len(rows)}.")
    return rows[0]


def noa_summary(profile: dict) -> dict:
    rows = [day for person in profile.get("piloto_legajos", []) for day in person.get("dias", [])]
    actual = int(profile["actual_centavos"])
    proposed = sum(int(day.get("grupal") or 0) + int(day.get("individual") or 0) +
                   int(day.get("polivalencia") or 0) for day in rows)
    group = sum(int(day.get("grupal") or 0) for day in rows)
    poly = sum(int(day.get("polivalencia") or 0) for day in rows)
    individual = sum(int(day.get("individual") or 0) for day in rows)
    return {
        "id": "noa-armado", "title": "NOA · Armado", "actual_centavos": actual,
        "propuesto_centavos": proposed, "grupal_centavos": group,
        "polivalencia_centavos": poly, "individual_centavos": individual,
        "grupal_mas_polivalencia_pct": 100 * (group + poly) / proposed if proposed else 0,
        "individual_pct": 100 * individual / proposed if proposed else 0,
        "excepcion": "",
    }


def merge_latest_presentation(fresh: dict) -> None:
    if not BASE_HTML.exists() or not BASE_JSON.exists():
        raise FileNotFoundError("Falta la versión reciente con el ajuste de Recepción Secos.")
    latest = json.loads(BASE_JSON.read_text(encoding="utf-8"))
    noa = deepcopy(profile_for(fresh))
    profiles = latest.get("perfiles", [])
    index = next((i for i, p in enumerate(profiles) if p.get("id") == "perfil-8"), None)
    if index is None:
        raise RuntimeError("No encontré perfil-8 en la presentación reciente.")
    profiles[index] = noa
    latest.update({key: fresh[key] for key in ("desde", "hasta", "dias", "cache_grupal", "snapshot_pagos", "generado")})
    fresh.clear()
    fresh.update(latest)


def preserve_other_scenarios(report: dict) -> list[dict]:
    """Keep every existing page payload; refresh only the NOA Armado pool summary."""
    summaries = deepcopy(report.get("escenarios_bolsa", []))
    profile = profile_for(report)
    refreshed = noa_summary(profile)
    item = next((s for s in summaries if s.get("id") == "noa-armado"), None)
    if item is None:
        raise RuntimeError("Falta el resumen de bolsa para NOA Armado en la presentación base.")
    item.update(refreshed)
    return summaries


def generate_presentation() -> None:
    original_analyze = impact.analyze
    original_apply = deck.apply_budget_neutral_scenario
    original_paths = (deck.HTML_OUT, deck.JSON_OUT, deck.PAYROLL_SOURCE)

    def merged_analyze(desde, hasta):
        fresh = original_analyze(desde, hasta)
        if (desde, hasta) != PERIOD:
            return fresh
        merge_latest_presentation(fresh)
        return fresh

    impact.analyze = merged_analyze
    deck.apply_budget_neutral_scenario = preserve_other_scenarios
    deck.HTML_OUT, deck.JSON_OUT, deck.PAYROLL_SOURCE = OUT_HTML, OUT_JSON, BASE_HTML
    try:
        deck.main()
    finally:
        impact.analyze = original_analyze
        deck.apply_budget_neutral_scenario = original_apply
        deck.HTML_OUT, deck.JSON_OUT, deck.PAYROLL_SOURCE = original_paths


async def recalculate() -> tuple[dict, dict]:
    group = await estudio.calculo_grupal(None, *PERIOD)
    individual = await estudio.recalcular_individual(None, *PERIOD)
    return group, individual


async def main() -> None:
    if AUDIT_JSON.exists():
        raise FileExistsError(f"Ya existe el respaldo {AUDIT_JSON}; no lo reemplazo.")
    if OUT_HTML.exists() or OUT_JSON.exists():
        raise FileExistsError("La salida de NOA Armado 800 ya existe; no la sobreescribo.")

    db = sqlite3.connect(DB, timeout=60)
    try:
        params = parameter_rows(db)
        scales = scale_rows(db)
        assert_preconditions(params, scales)
        source = json.loads(BASE_JSON.read_text(encoding="utf-8"))
        old_noa = next(p for p in source["perfiles"] if p.get("id") == "perfil-8")
        projection = budget_projection(db, int(old_noa["actual_centavos"]))
        cache = db.execute("""SELECT calculado_at FROM lab_calculo_grupal_cache
            WHERE fecha_desde=? AND fecha_hasta=?""", (START_DB, END_DB)).fetchone()
        if not cache:
            raise RuntimeError("No existe el caché grupal completo de agosto–septiembre 2026.")
        before = {"parametros": params, "escalas": scales}
        execution = datetime.now().astimezone().isoformat(timespec="seconds")
        AUDIT_JSON.write_text(json.dumps({"ejecucion": execution, "periodo": PERIOD,
                                         "cache_grupal_anterior": cache[0], "proyeccion_prevista": projection,
                                         "antes": before},
                                        ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        db.close()

    execution = datetime.now().astimezone().isoformat(timespec="seconds")
    apply_parameters(before, execution)
    estudio._admin = admin_local
    try:
        group, individual = await recalculate()
        fresh = impact.analyze(*PERIOD)
        profile = profile_for(fresh)
        summary = noa_summary(profile)
        delta = summary["propuesto_centavos"] - summary["actual_centavos"]
        if (float(profile["objetivo"]) != NEW_GROUP or
                [int(row["desde_uc"]) for row in profile["escala_individual"]] != LEVELS):
            raise RuntimeError("El caché recalculado no refleja el umbral y los cinco niveles esperados.")
        if abs(delta) > 1:
            raise RuntimeError(f"La bolsa no quedó neutra: diferencia {delta} centavos; se revierte la configuración.")

        winners, losers, equals = profile["mas"], profile["menos"], profile["igual"]
        loss_extra = 0
        for person in profile.get("piloto_legajos", []):
            old = sum(int(day.get("actual") or 0) for day in person.get("dias", []))
            new = sum(int(day.get("grupal") or 0) + int(day.get("individual") or 0) +
                      int(day.get("polivalencia") or 0) for day in person.get("dias", []))
            loss_extra += max(old - new, 0)

        result_audit = json.loads(AUDIT_JSON.read_text(encoding="utf-8"))
        result_audit.update({
            "ejecucion_aplicada": execution,
            "despues": {"umbral_grupal": NEW_GROUP, "niveles_individuales": LEVELS,
                        "premio_grupal_diario": NEW_GROUP_AWARD, "premios_individuales_diarios": LEVEL_AWARDS},
            "recalculo": {"grupos": len(group.get("nivel_2", [])),
                          "legajo_dias": len(group.get("nivel_3", [])),
                          "cache_individual": individual,
                          "cache_grupal_nuevo": fresh.get("cache_grupal")},
            "resultado": {"bolsa_actual_centavos": summary["actual_centavos"],
                          "bolsa_nueva_centavos": summary["propuesto_centavos"],
                          "diferencia_centavos": delta, "legajos_mas": winners,
                          "legajos_menos": losers, "legajos_iguales": equals,
                          "extra_estimado_para_que_nadie_cobre_menos_centavos": loss_extra,
                          "umbral_cumple_dias_consolidados": profile["cumple"],
                          "dias_con_base": profile["con_base"],
                          "participacion_grupal_polivalencia_pct": summary["grupal_mas_polivalencia_pct"],
                          "participacion_individual_pct": summary["individual_pct"]},
        })
        AUDIT_JSON.write_text(json.dumps(result_audit, ensure_ascii=False, indent=2), encoding="utf-8")

        merge_latest_presentation(fresh)
        fresh["escenarios_bolsa"] = json.loads(BASE_JSON.read_text(encoding="utf-8"))["escenarios_bolsa"]
        # The generator's analyzer hook merges again when main() requests its report.
        generate_presentation()
        output = json.loads(OUT_JSON.read_text(encoding="utf-8"))
        output_profile = next(p for p in output["perfiles"] if p.get("id") == "perfil-8")
        output_summary = next(s for s in output["escenarios_bolsa"] if s.get("id") == "noa-armado")
        if output_profile["objetivo"] != NEW_GROUP or abs(output_profile["nuevo_centavos"] - output_profile["actual_centavos"]) > 1:
            raise RuntimeError("La presentación generada no conserva el umbral o la bolsa neutra esperada.")
        print(json.dumps({"html": str(OUT_HTML), "json": str(OUT_JSON), "auditoria": str(AUDIT_JSON),
                          "umbral": output_profile["objetivo"],
                          "niveles": [row["desde_uc"] for row in output_profile["escala_individual"]],
                          "premio_grupal": output_profile["premio_grupal"],
                          "premios_individuales": [row["premio"] for row in output_profile["escala_individual"]],
                          "bolsa_actual": output_summary["actual_centavos"] / 100,
                          "bolsa_nueva": output_summary["propuesto_centavos"] / 100,
                          "diferencia_centavos": output_summary["propuesto_centavos"] - output_summary["actual_centavos"],
                          "mas_menos_igual": [output_profile["mas"], output_profile["menos"], output_profile["igual"]],
                          "extra_para_que_nadie_cobre_menos": loss_extra / 100,
                          "cumplimiento_consolidado": f"{output_profile['cumple']}/{output_profile['con_base']}",
                          "cache_grupal": output.get("cache_grupal")}, ensure_ascii=False, indent=2))
    except Exception:
        restore_config(before)
        try:
            await recalculate()
        except Exception as recalc_error:
            print(f"ATENCIÓN: los parámetros fueron restaurados, pero falló la reconstrucción del caché anterior: {recalc_error}", file=sys.stderr)
        raise


if __name__ == "__main__":
    asyncio.run(main())
