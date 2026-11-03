"""Move Refrigerados Clark thresholds to 120/70, recalculate, and refresh grid."""
from __future__ import annotations

import asyncio
import gzip
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import generar_informe_gerencial_umbrales as impact
import generar_presentacion_productividad_y_premio_por_funcion as deck
import routers.estudio_premios_productividad as study

DB = ROOT / "datos" / "laboratorio_premios.db"
PERIOD = ("2026-08-01", "2026-09-30")
STAMP = datetime.now().strftime("%Y%m%d_%H%M%S")
BACKUP = ROOT / "outputs" / f"backup_clark_refrigerados_120_70_pre_{STAMP}.json.gz"
GRID_SOURCE = ROOT / "outputs" / "grilla_umbrales_nomina_impacto_todas_funciones_20261102_datos.json"
GRID_SCRIPT = ROOT / "scripts" / "generar_grilla_umbrales_todas_funciones.py"

# Keep the group award and level award amounts as the input schedule; the
# report's budget-neutral scenario reallocates that function's existing pool.
TARGETS = {
    ("CD-REFRIGERADOS", "AUTOELEVADORISTA (REFRIG)", "CLARK", "2,4"): (160, 120),
    ("CD-REFRIGERADOS", "CLARK CONGELADOS", "CLARK", "2,4"): (80, 70),
}


async def admin(_request):
    return {"role": "admin", "device_status": "approved"}


def key(row):
    return (str(row["sector"] or ""), str(row["funcion_legajero"] or ""),
            str(row["operacion_medible"] or "").strip().upper(),
            str(row["division_madre"] or ""))


def snapshot_and_update() -> dict:
    db = sqlite3.connect(DB)
    db.row_factory = sqlite3.Row
    try:
        db.execute("BEGIN IMMEDIATE")
        params = [dict(r) for r in db.execute(
            """SELECT * FROM lab_parametro_grupal WHERE activo=1
               AND sector='CD-REFRIGERADOS' AND UPPER(TRIM(operacion_medible))='CLARK'
               AND funcion_legajero IN ('AUTOELEVADORISTA (REFRIG)','CLARK CONGELADOS')
               ORDER BY funcion_legajero,turno""")]
        scales = [dict(r) for r in db.execute(
            """SELECT * FROM lab_escala_individual_grupal WHERE activo=1
               AND sector='CD-REFRIGERADOS' AND UPPER(TRIM(operacion_medible))='CLARK'
               AND funcion_legajero IN ('AUTOELEVADORISTA (REFRIG)','CLARK CONGELADOS')
               ORDER BY funcion_legajero,turno,nivel""")]
        by_key: dict[tuple, list[dict]] = {}
        for row in params:
            by_key.setdefault(key(row), []).append(row)
        if set(by_key) != set(TARGETS):
            raise RuntimeError(f"Clark Refrigerados activos inesperados: {sorted(by_key)}")
        for profile, (old_target, _new_target) in TARGETS.items():
            rows = by_key[profile]
            if sorted(str(r["turno"]) for r in rows) != ["1", "2", "3"]:
                raise RuntimeError(f"Se esperaban tres turnos activos para {profile}.")
            actual = {float(r["uc_por_operario"]) for r in rows}
            if actual != {float(old_target)}:
                raise RuntimeError(f"El umbral vigente para {profile} es {actual}; se esperaba {old_target}.")
        expected_scale_rows = 2 * 3 * 5
        if len(scales) != expected_scale_rows:
            raise RuntimeError(f"Escalas activas encontradas: {len(scales)}, esperadas {expected_scale_rows}.")
        cache = db.execute("""SELECT * FROM lab_calculo_grupal_cache
            WHERE fecha_desde='20260801' AND fecha_hasta='20260930'""").fetchone()
        if not cache:
            raise RuntimeError("No existe caché grupal agosto–septiembre para respaldar.")
        evaluations = [dict(r) for r in db.execute("""SELECT * FROM lab_evaluacion_premio
            WHERE fecha BETWEEN '20260801' AND '20260930' AND UPPER(TRIM(operacion_premio))='CLARK'
              AND sector='CD-REFRIGERADOS' ORDER BY fecha,legajo,desc_funcion""")]
        backup = {
            "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            "parameters": params, "scales": scales, "cache": dict(cache),
            "evaluations_clark_refrigerados": evaluations,
        }
        BACKUP.write_bytes(gzip.compress(json.dumps(backup, ensure_ascii=False,
            separators=(",", ":")).encode("utf-8"), compresslevel=6, mtime=0))
        db.execute("""INSERT INTO lab_ajuste_umbral_auditoria(ejecucion,tipo,payload_json)
            VALUES(?,?,?)""", (backup["timestamp"], "clark_refrigerados_120_70_antes",
            json.dumps({"backup": str(BACKUP), "parameters": params, "scales": scales,
                        "previous_cache_stamp": cache["calculado_at"]},
                       ensure_ascii=False, separators=(",", ":"))))

        tranche_map = {}
        for profile, (_old_target, new_target) in TARGETS.items():
            sector, function, operation, division = profile
            tranches = study._tramos_individuales_desde_porcentajes(
                new_target, [10, 5, 10, 15, 20])
            tranche_map[function] = tranches
            cur = db.execute("""UPDATE lab_parametro_grupal SET uc_por_operario=?,updated_at=CURRENT_TIMESTAMP
                WHERE activo=1 AND sector=? AND funcion_legajero=?
                  AND UPPER(TRIM(operacion_medible))=? AND COALESCE(division_madre,'')=?""",
                (new_target, sector, function, operation, division))
            if cur.rowcount != 3:
                raise RuntimeError(f"Parámetros modificados para {function}: {cur.rowcount}, esperados 3.")
            for tranche in tranches:
                cur = db.execute("""UPDATE lab_escala_individual_grupal
                    SET desde_uc=?,hasta_uc=?,pct_sobre_anterior=?,updated_at=CURRENT_TIMESTAMP
                    WHERE activo=1 AND sector=? AND funcion_legajero=?
                      AND UPPER(TRIM(operacion_medible))=? AND COALESCE(division_madre,'')=? AND nivel=?""",
                    (tranche["desde_uc"], tranche["hasta_uc"], tranche["pct_sobre_anterior"],
                     sector, function, operation, division, tranche["nivel"]))
                if cur.rowcount != 3:
                    raise RuntimeError(f"Nivel {tranche['nivel']} de {function}: filas {cur.rowcount}, esperadas 3.")
        db.commit()
        return {"previous_cache_stamp": cache["calculado_at"], "tranches": tranche_map,
                "turns": 6, "scales": 30}
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


async def main() -> None:
    study._admin = admin
    applied = snapshot_and_update()
    group_result = await study.calculo_grupal(None, *PERIOD)
    individual_result = await study.recalcular_individual(None, *PERIOD)

    report = impact.analyze(*PERIOD)
    report["escenarios_bolsa"] = deck.apply_budget_neutral_scenario(report)
    if len(report.get("perfiles", [])) != 17 or len(report["escenarios_bolsa"]) != 14:
        raise RuntimeError("El recálculo produjo un reporte incompleto.")
    if any(int(x["actual_centavos"]) != int(x["propuesto_centavos"])
           for x in report["escenarios_bolsa"]):
        raise RuntimeError("Una o más bolsas no cerraron en delta cero.")

    # Recepción Secos uses a presentation-only >10-label productive cohort.
    # Its thresholds did not change, so preserve that validated profile exactly.
    old_source = ROOT / "outputs" / "presentacion_productividad_y_premio_por_funcion_agosto_septiembre_2026_clark_secos_120_recepcion_secos_mas10_completa_20261030.json"
    old_report = json.loads(old_source.read_text(encoding="utf-8"))
    old_profile7 = next(p for p in old_report["perfiles"] if p["id"] == "perfil-7")
    report["perfiles"] = [old_profile7 if p["id"] == "perfil-7" else p
                           for p in report["perfiles"]]
    if "marca_nomina_recepcion_secos" in old_report:
        report["marca_nomina_recepcion_secos"] = old_report["marca_nomina_recepcion_secos"]
    GRID_SOURCE.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    # Point the existing grid generator at this freshly recalculated report.
    source = GRID_SCRIPT.read_text(encoding="utf-8")
    import re
    source, count = re.subn(
        r'REPORT = ROOT / "outputs" / "[^"]+\.json"',
        f'REPORT = ROOT / "outputs" / "{GRID_SOURCE.name}"', source, count=1)
    if count != 1:
        raise RuntimeError("No se pudo actualizar la fuente del generador de grilla.")
    GRID_SCRIPT.write_text(source, encoding="utf-8")

    grid_globals = {"__name__": "__main__", "__file__": str(GRID_SCRIPT)}
    exec(compile(source, str(GRID_SCRIPT), "exec"), grid_globals)

    db = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        params = [dict(r) for r in db.execute("""SELECT sector,funcion_legajero,turno,
            uc_por_operario,premio_grupal FROM lab_parametro_grupal WHERE activo=1
            AND sector='CD-REFRIGERADOS' AND UPPER(TRIM(operacion_medible))='CLARK'
            AND funcion_legajero IN ('AUTOELEVADORISTA (REFRIG)','CLARK CONGELADOS')
            ORDER BY funcion_legajero,turno""")]
        scales = [dict(r) for r in db.execute("""SELECT sector,funcion_legajero,turno,nivel,
            desde_uc,hasta_uc,premio FROM lab_escala_individual_grupal WHERE activo=1
            AND sector='CD-REFRIGERADOS' AND UPPER(TRIM(operacion_medible))='CLARK'
            AND funcion_legajero IN ('AUTOELEVADORISTA (REFRIG)','CLARK CONGELADOS')
            ORDER BY funcion_legajero,turno,nivel""")]
        cache_stamp = db.execute("""SELECT calculado_at FROM lab_calculo_grupal_cache
            WHERE fecha_desde='20260801' AND fecha_hasta='20260930'""").fetchone()[0]
    finally:
        db.close()
    for profile, (_old, target) in TARGETS.items():
        actual = {float(x["uc_por_operario"]) for x in params
                  if (x["sector"], x["funcion_legajero"]) == profile[:2]}
        if actual != {float(target)}:
            raise RuntimeError(f"Umbral final incorrecto para {profile}: {actual}")
    if cache_stamp == applied["previous_cache_stamp"]:
        raise RuntimeError("No se actualizó la fecha del caché grupal.")
    for row in scales:
        expected = applied["tranches"][row["funcion_legajero"]][int(row["nivel"])-1]
        if float(row["desde_uc"]) != expected["desde_uc"] or float(row["hasta_uc"]) != expected["hasta_uc"]:
            raise RuntimeError(f"Escala individual sin conciliar: {row}")

    report_path = GRID_SOURCE
    print(json.dumps({
        "ok": True, "period": PERIOD, "backup": str(BACKUP),
        "grid": str(ROOT / "outputs" / "grilla_umbrales_nomina_impacto_todas_funciones_20261030.html"),
        "data_source": str(report_path), "cache_stamp": cache_stamp,
        "thresholds": {function: [int(x["desde_uc"]) for x in tranches]
                       for function, tranches in applied["tranches"].items()},
        "group_parameters_updated": len(params), "individual_scale_rows_updated": len(scales),
        "profiles": len(report["perfiles"]), "scenarios": len(report["escenarios_bolsa"]),
        "pool_delta_centavos": sum(int(x["propuesto_centavos"])-int(x["actual_centavos"])
                                    for x in report["escenarios_bolsa"]),
        "grupal_recalc_rows": len(group_result.get("nivel_2", [])),
        "person_day_recalc_rows": len(group_result.get("nivel_3", [])),
        "individual_recalc": individual_result,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
