"""Apply the confirmed October 2026 thresholds and rebuild the Aug–Sep caches/deck.

Only the confirmed profiles are changed. Existing cache data is snapshotted in
the audit table before the recalculation, and the Recepción Secos presentation
continues to exclude legajo 57686 from its modeled productive cohort.
"""
from __future__ import annotations

import asyncio
import base64
from datetime import datetime
import gzip
import importlib.util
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

DB = ROOT / "datos" / "laboratorio_premios.db"
PERIOD = ("2026-08-01", "2026-09-30")
SOURCE_HTML = ROOT / "outputs" / "presentacion_productividad_y_premio_por_funcion_agosto_septiembre_2026_noa_armado_850_vs_800_revisada_20261029.html"
TEMP_HTML = ROOT / "outputs" / ".presentacion_umbrales_acordados_20261029_intermedia.html"
TEMP_JSON = TEMP_HTML.with_suffix(".json")
FINAL_HTML = ROOT / "outputs" / "presentacion_productividad_y_premio_por_funcion_agosto_septiembre_2026_umbrales_acordados_20261029.html"
FINAL_JSON = FINAL_HTML.with_suffix(".json")
AUDIT_EXECUTION = datetime.now().astimezone().isoformat(timespec="seconds")

# (sector, legajero function, measured operation, division): new group target
UPDATES = {
    ("CD-SECOS - ZONA 1", "CARGADOR DE SECOS", "PALETS OPERADOS", "1,6"): 140,
    ("CD-SECOS - ZONA 1", "RECEPCIONISTA", "RECEPCION", "1"): 100,
    ("CD-SECOS - ZONA 2", "RECEPCIONISTA DE SECO", "RECEPCION", "1"): 100,
    ("CD-NOA", "ARMADOR", "ARMADO", "6"): 850,
    ("CD-NOA", "AUTOELEVADORISTA ARMADO Y GUARDADO NOA", "CLARK", "6"): 120,
    ("CD-NOA", "RECEPCIONISTA", "RECEPCION", "6"): 80,
    ("CD-REFRIGERADOS", "AUTOELEVADORISTA (REFRIG)", "CLARK", "2,4"): 160,
    ("CD-REFRIGERADOS", "CLARK CONGELADOS", "CLARK", "2,4"): 80,
    ("CD-REFRIGERADOS", "CARGADOR (REFRIG)", "PALETS OPERADOS", "2,4"): 100,
}

OLD_EXPECTED = {
    ("CD-SECOS - ZONA 1", "CARGADOR DE SECOS", "PALETS OPERADOS", "1,6"): 110,
    ("CD-SECOS - ZONA 1", "RECEPCIONISTA", "RECEPCION", "1"): 81,
    ("CD-SECOS - ZONA 2", "RECEPCIONISTA DE SECO", "RECEPCION", "1"): 81,
    ("CD-NOA", "ARMADOR", "ARMADO", "6"): 800,
    ("CD-NOA", "AUTOELEVADORISTA ARMADO Y GUARDADO NOA", "CLARK", "6"): 118,
    ("CD-NOA", "RECEPCIONISTA", "RECEPCION", "6"): 70,
    ("CD-REFRIGERADOS", "AUTOELEVADORISTA (REFRIG)", "CLARK", "2,4"): 118,
    ("CD-REFRIGERADOS", "CLARK CONGELADOS", "CLARK", "2,4"): 70,
    ("CD-REFRIGERADOS", "CARGADOR (REFRIG)", "PALETS OPERADOS", "2,4"): 120,
}


async def admin_local(_request):
    return {"role": "admin", "device_status": "approved"}


def _key(row: dict) -> tuple[str, str, str, str]:
    return (str(row["sector"] or "").strip(), str(row["funcion_legajero"] or "").strip(),
            str(row["operacion_medible"] or "").strip().upper(), str(row["division_madre"] or ""))


def _read_850_awards(db: sqlite3.Connection) -> tuple[dict[str, float], dict[int, float]]:
    old_params = db.execute("""SELECT payload_json FROM lab_ajuste_umbral_auditoria
        WHERE tipo='noa_armado_800_antes' ORDER BY rowid DESC LIMIT 1""").fetchone()
    old_scales = db.execute("""SELECT payload_json FROM lab_ajuste_umbral_auditoria
        WHERE tipo='noa_armado_800_escalas_antes' ORDER BY rowid DESC LIMIT 1""").fetchone()
    if not old_params or not old_scales:
        raise RuntimeError("Falta la auditoría del escenario anterior de NOA Armado; no se puede restaurar con seguridad el escenario 850.")
    params = json.loads(old_params[0]).get("parametros", [])
    scales = json.loads(old_scales[0]).get("escalas", [])
    if len(params) != 3 or {float(row["uc_por_operario"]) for row in params} != {850.0}:
        raise RuntimeError("La auditoría previa no contiene los 3 parámetros de NOA Armado con umbral 850.")
    group_awards = {str(row["turno"]): float(row["premio_grupal"]) for row in params}
    scale_awards: dict[int, float] = {}
    for row in scales:
        level = int(row["nivel"])
        award = float(row["premio"])
        if level in scale_awards and scale_awards[level] != award:
            raise RuntimeError(f"Premios históricos distintos entre turnos en NOA Armado, nivel {level}.")
        scale_awards[level] = award
    if set(scale_awards) != {1, 2, 3, 4, 5} or set(group_awards) != {"1", "2", "3"}:
        raise RuntimeError("La auditoría previa de NOA Armado está incompleta.")
    return group_awards, scale_awards


def save_audit_and_apply() -> dict:
    db = sqlite3.connect(DB)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN IMMEDIATE")
        params = [dict(row) for row in db.execute(
            "SELECT * FROM lab_parametro_grupal WHERE activo=1 ORDER BY sector,funcion_legajero,turno")]
        by_key: dict[tuple[str, str, str, str], list[dict]] = {}
        for row in params:
            by_key.setdefault(_key(row), []).append(row)
        if not set(UPDATES).issubset(by_key):
            raise RuntimeError(f"No están activos todos los perfiles requeridos: {sorted(set(UPDATES)-set(by_key))}")
        for key, old_value in OLD_EXPECTED.items():
            rows = by_key.get(key, [])
            if sorted(str(row["turno"]) for row in rows) != ["1", "2", "3"]:
                raise RuntimeError(f"Se esperaban 3 turnos activos para {key}.")
            actual_values = {float(row["uc_por_operario"]) for row in rows}
            if actual_values != {float(old_value)}:
                raise RuntimeError(f"El umbral actual de {key} cambió: {actual_values}; se esperaba {old_value}.")

        group_awards_850, individual_awards_850 = _read_850_awards(db)
        scales = [dict(row) for row in db.execute(
            "SELECT * FROM lab_escala_individual_grupal WHERE activo=1 ORDER BY sector,funcion_legajero,turno,operacion_medible,division_madre,nivel")]
        cache = db.execute("""SELECT * FROM lab_calculo_grupal_cache
            WHERE fecha_desde='20260801' AND fecha_hasta='20260930'""").fetchone()
        if not cache:
            raise RuntimeError("No existe el caché actual agosto–septiembre para respaldar antes de recalcular.")
        cache_snapshot = json.dumps(dict(cache), ensure_ascii=False, separators=(",", ":"))
        compressed_cache = base64.b64encode(gzip.compress(cache_snapshot.encode("utf-8"), compresslevel=6, mtime=0)).decode("ascii")
        individual_cache = [dict(row) for row in db.execute(
            "SELECT * FROM lab_evaluacion_premio WHERE fecha>='20260801' AND fecha<='20260930' ORDER BY fecha,legajo,desc_funcion,sector,operacion_premio,grupo_productivo")]
        audit = {
            "execution": AUDIT_EXECUTION,
            "actualizaciones": [{"perfil": list(key), "umbral_anterior": OLD_EXPECTED[key], "umbral_nuevo": value}
                                for key, value in UPDATES.items()],
            "noop": ["NOA Clamp", "Refrigerados Recepción / camada", "Control", "NOA Armado umbral alternativo 800"],
            "noa_armado_850_premio_grupal_por_turno": group_awards_850,
            "noa_armado_850_premio_individual_por_nivel": individual_awards_850,
        }
        db.execute("""INSERT INTO lab_ajuste_umbral_auditoria(ejecucion,tipo,payload_json)
            VALUES(?,?,?)""", (AUDIT_EXECUTION, "umbrales_reunion_20261029_antes_parametros", json.dumps(params, ensure_ascii=False)))
        db.execute("""INSERT INTO lab_ajuste_umbral_auditoria(ejecucion,tipo,payload_json)
            VALUES(?,?,?)""", (AUDIT_EXECUTION, "umbrales_reunion_20261029_antes_escalas", json.dumps(scales, ensure_ascii=False)))
        db.execute("""INSERT INTO lab_ajuste_umbral_auditoria(ejecucion,tipo,payload_json)
            VALUES(?,?,?)""", (AUDIT_EXECUTION, "umbrales_reunion_20261029_antes_cache_gzip_base64",
                                json.dumps({"encoding": "gzip+base64", "cache": compressed_cache}, separators=(",", ":"))))
        db.execute("""INSERT INTO lab_ajuste_umbral_auditoria(ejecucion,tipo,payload_json)
            VALUES(?,?,?)""", (AUDIT_EXECUTION, "umbrales_reunion_20261029_antes_cache_individual",
                                json.dumps(individual_cache, ensure_ascii=False)))
        db.execute("""INSERT INTO lab_ajuste_umbral_auditoria(ejecucion,tipo,payload_json)
            VALUES(?,?,?)""", (AUDIT_EXECUTION, "umbrales_reunion_20261029_aplicacion",
                                json.dumps(audit, ensure_ascii=False)))

        for key, target in UPDATES.items():
            sector, function, operation, division = key
            group_award_by_shift = group_awards_850 if key == ("CD-NOA", "ARMADOR", "ARMADO", "6") else {}
            for row in by_key[key]:
                award = group_award_by_shift.get(str(row["turno"]))
                if award is None:
                    db.execute("""UPDATE lab_parametro_grupal SET uc_por_operario=?,updated_at=CURRENT_TIMESTAMP
                        WHERE activo=1 AND sector=? AND funcion_legajero=? AND turno=?
                          AND UPPER(TRIM(operacion_medible))=? AND COALESCE(division_madre,'')=?""",
                               (target, sector, function, row["turno"], operation, division))
                else:
                    db.execute("""UPDATE lab_parametro_grupal SET uc_por_operario=?,premio_grupal=?,updated_at=CURRENT_TIMESTAMP
                        WHERE activo=1 AND sector=? AND funcion_legajero=? AND turno=?
                          AND UPPER(TRIM(operacion_medible))=? AND COALESCE(division_madre,'')=?""",
                               (target, award, sector, function, row["turno"], operation, division))
        db.commit()
        return {"group_awards_850": group_awards_850, "individual_awards_850": individual_awards_850,
                "audit_execution": AUDIT_EXECUTION, "cache_snapshot_compressed_bytes": len(compressed_cache),
                "previous_cache_stamp": str(cache["calculado_at"])}
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def restore_noa_individual_awards(prizes: dict[int, float]) -> None:
    db = sqlite3.connect(DB)
    try:
        db.execute("BEGIN IMMEDIATE")
        for level, award in prizes.items():
            result = db.execute("""UPDATE lab_escala_individual_grupal SET premio=?,updated_at=CURRENT_TIMESTAMP
                WHERE activo=1 AND sector='CD-NOA' AND funcion_legajero='ARMADOR'
                  AND UPPER(TRIM(operacion_medible))='ARMADO' AND COALESCE(division_madre,'')='6' AND nivel=?""",
                                (award, level))
            if result.rowcount != 3:
                raise RuntimeError(f"Se restauraron {result.rowcount} premios del nivel {level} NOA Armado; se esperaban 3 turnos.")
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def run_deck() -> dict:
    if not SOURCE_HTML.exists():
        raise FileNotFoundError(SOURCE_HTML)
    old = (deck.PAYROLL_SOURCE, deck.HTML_OUT, deck.JSON_OUT)
    old_excluded = set(deck.PAYROLL_EXCLUDE_PROFILES)
    try:
        deck.PAYROLL_SOURCE = SOURCE_HTML
        deck.PAYROLL_EXCLUDE_PROFILES = {"perfil-18"}
        payroll = deck.cached_payroll_payload()
        if not payroll or len(payroll.get("perfil-7", [])) != 24 * 43:
            raise RuntimeError("El deck base no conserva la nómina ajustada de Recepción Secos (24 legajos × 43 días).")
        if any(str(row.get("legajo")) == "57686" for row in payroll["perfil-7"]):
            raise RuntimeError("La nómina base volvió a incluir el legajo excluido de Recepción Secos.")
        deck.HTML_OUT = TEMP_HTML
        deck.JSON_OUT = TEMP_JSON
        deck.main()
    finally:
        deck.PAYROLL_SOURCE, deck.HTML_OUT, deck.JSON_OUT = old
        deck.PAYROLL_EXCLUDE_PROFILES = old_excluded
    spec = importlib.util.spec_from_file_location(
        "recalcular_recepcion_secos_20261029", ROOT / "scripts" / "recalcular_presentacion_recepcion_secos_nomina_productiva_20261029.py")
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    module.LATEST_HTML = TEMP_HTML
    module.OUTPUT_HTML = FINAL_HTML
    module.OUTPUT_JSON = FINAL_JSON
    module.FTE_CHECKPOINT = ROOT / "outputs" / ".recepcion_secos_fte_recalc_checkpoint_umbrales.json"
    module.main()
    # The merged final HTML now contains the updated payroll and report details.
    TEMP_HTML.unlink(missing_ok=True)
    TEMP_JSON.unlink(missing_ok=True)
    return {"html": str(FINAL_HTML), "json": str(FINAL_JSON)}


async def main() -> None:
    if not SOURCE_HTML.exists():
        raise FileNotFoundError(SOURCE_HTML)
    estudio._admin = admin_local
    applied = save_audit_and_apply()
    scales = await estudio.generar_escalas_individuales_grupales(None)
    restore_noa_individual_awards(applied["individual_awards_850"])
    group = await estudio.calculo_grupal(None, *PERIOD)
    individual = await estudio.recalcular_individual(None, *PERIOD)
    report = impact.analyze(*PERIOD)

    db = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        params = [dict(row) for row in db.execute("SELECT * FROM lab_parametro_grupal WHERE activo=1")]
        cache = dict(db.execute("SELECT * FROM lab_calculo_grupal_cache WHERE fecha_desde='20260801' AND fecha_hasta='20260930'").fetchone())
        scale_rows = [dict(row) for row in db.execute("""SELECT * FROM lab_escala_individual_grupal WHERE activo=1
            AND TRIM(COALESCE(operacion_medible,''))<>'' ORDER BY sector,funcion_legajero,turno,nivel""")]
        individual_rows = db.execute("SELECT COUNT(*) FROM lab_evaluacion_premio WHERE fecha>='20260801' AND fecha<='20260930'").fetchone()[0]
    finally:
        db.close()
    params_by_key: dict[tuple, list[dict]] = {}
    for row in params:
        params_by_key.setdefault(_key(row), []).append(row)
    for key, target in UPDATES.items():
        actual = {float(row["uc_por_operario"]) for row in params_by_key.get(key, [])}
        if actual != {float(target)}:
            raise RuntimeError(f"No se confirmó el umbral para {key}: {actual}, esperado {target}.")
    expected_levels = {1: 935, 2: 982, 3: 1080, 4: 1242, 5: 1491}
    for row in scale_rows:
        key = _key(row)
        if key in UPDATES:
            expected = round(UPDATES[key] * 1.1) if int(row["nivel"]) == 1 else None
            # Verify every threshold against the shared progression helper.
            tramo = estudio._tramos_individuales_desde_porcentajes(float(UPDATES[key]), [10, 5, 10, 15, 20])[int(row["nivel"]) - 1]
            if float(row["desde_uc"]) != float(tramo["desde_uc"]):
                raise RuntimeError(f"Escala desactualizada para {key}, nivel {row['nivel']}.")
        if key == ("CD-NOA", "ARMADOR", "ARMADO", "6"):
            if float(row["premio"]) != applied["individual_awards_850"][int(row["nivel"])]:
                raise RuntimeError(f"Premio individual de retorno a 850 no coincide para nivel {row['nivel']}.")
    if str(cache["calculado_at"]) == applied["previous_cache_stamp"]:
        raise RuntimeError("El caché grupal conserva la fecha anterior; el recálculo no se reflejó.")
    if len(report.get("perfiles", [])) < 17:
        raise RuntimeError(f"El informe regresó solo {len(report.get('perfiles', []))} perfiles.")

    final_files = run_deck()
    final_html = FINAL_HTML.read_text(encoding="utf-8")
    if "57686" in final_html:
        raise RuntimeError("El legajo excluido de Recepción Secos aparece en el HTML final.")
    report_payloads = [json.loads(match.group(1)) for match in __import__("re").finditer(
        r'<script id="report-data" type="application/json">\s*(.*?)\s*</script>', final_html, __import__("re").S)]
    final_report = max(report_payloads, key=lambda data: len(data.get("perfiles", []))) if report_payloads else {}
    final_profiles = final_report.get("perfiles", [])
    noa_pages = [profile for profile in final_profiles
                 if "NOA" in str(profile.get("sector") or "").upper()
                 and str(profile.get("funcion") or "").upper() == "ARMADOR"]
    if len(noa_pages) != 1 or float(noa_pages[0].get("objetivo") or 0) != 850:
        raise RuntimeError("El HTML final conservó la alternativa NOA Armado 800.")
    result = {
        "ok": True,
        "auditoria": applied["audit_execution"],
        "periodo": PERIOD,
        "cache_grupal_calculado_at": cache["calculado_at"],
        "caches": {"perfiles_activos": len(report["perfiles"]), "filas_grupo": len(group.get("nivel_2", [])),
                   "filas_legajo_dia": len(group.get("nivel_3", [])), "filas_individuales": individual_rows,
                   "resultado_individual": individual, "escalas": scales},
        "actualizaciones": [{"perfil": list(key), "umbral": target} for key, target in UPDATES.items()],
        "no_cambios": ["NOA Clamp (continúa como Clark)", "Refrigerados Recepción/camada", "Control", "alternativa NOA Armado 800"],
        "noa_armado_850": {"premio_grupal_por_turno": applied["group_awards_850"],
                           "premios_individuales": applied["individual_awards_850"], "niveles": expected_levels},
        "presentacion": final_files,
        "fuente_nomina_recepcion_secos": "Se mantiene la cohorte productiva ya acordada; el legajero maestro no se modifica.",
    }
    summary_path = FINAL_JSON.with_name(FINAL_JSON.stem + "_recalculo.json")
    summary_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
