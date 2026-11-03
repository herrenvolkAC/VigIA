"""Rebuild only the Recepción Secos scenario in the approved full deck.

The HR roster and production caches are read-only inputs. A scenario-only mark
classifies current Recepción Secos legajos by valid physical pallet labels in
the Aug–Sep 2026 weekday period; only the productive cohort is recalculated.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import json
import math
import base64
import gzip
from pathlib import Path
import re
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import generar_informe_gerencial_umbrales as impact
import generar_presentacion_productividad_y_premio_por_funcion as deck
import gerencial_umbrales_compacto as compact
import gerencial_umbrales_piloto as pilot

PERIOD_START = "20260801"
PERIOD_END = "20260930"
PROFILE_ID = "perfil-7"
PROFILE_KEY = ("CD-SECOS - ZONA 2", "RECEPCIONISTA DE SECO", "RECEPCION", "1")
LATEST_HTML = ROOT / "outputs" / "presentacion_productividad_y_premio_por_funcion_agosto_septiembre_2026_clark_secos_120_20261030_150148.html"
OUTPUT_HTML = ROOT / "outputs" / "presentacion_productividad_y_premio_por_funcion_agosto_septiembre_2026_clark_secos_120_recepcion_secos_mas10_completa_20261030.html"
OUTPUT_JSON = OUTPUT_HTML.with_suffix(".json")
FTE_CHECKPOINT = ROOT / "outputs" / ".recepcion_secos_fte_recalc_checkpoint.json"
EXCLUDED_LEGAJOS = {"57686"}


def weekday_calendar() -> list[str]:
    day = date(2026, 8, 1)
    end = date(2026, 9, 30)
    result = []
    while day <= end:
        if day.weekday() < 5:
            result.append(day.strftime("%Y%m%d"))
        day += timedelta(days=1)
    return result


def read_source_rows(days: set[str]):
    db_path = ROOT / "datos" / "laboratorio_premios.db"
    connection = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        cache = connection.execute(
            """SELECT calculado_at,nivel_2_json,nivel_3_json
               FROM lab_calculo_grupal_cache
               WHERE fecha_desde=? AND fecha_hasta=? ORDER BY calculado_at DESC LIMIT 1""",
            (PERIOD_START, PERIOD_END),
        ).fetchone()
        if not cache:
            raise RuntimeError("No se encontró el cache fuente agosto–septiembre 2026.")
        # The cache was recalculated later for the NOA Armado scenario. Its
        # current receipt detail is accepted only after the strict summary/detail
        # reconciliation below and the 100-pallet parameter check in main().
        roster = [row for row in json.loads(cache["nivel_3_json"])
                  if row.get("fecha") in days and
                  (row.get("sector"), row.get("funcion_legajero"), row.get("operacion"),
                   str(row.get("division_madre") or "")) == PROFILE_KEY]
        daily = [row for row in json.loads(cache["nivel_2_json"])
                 if row.get("fecha") in days and
                 (row.get("sector"), row.get("funcion_legajero"), row.get("operacion"),
                  str(row.get("division_madre") or "")) == PROFILE_KEY]
        labels = defaultdict(Counter)
        for row in connection.execute(
            """SELECT fecha,CAST(legajo AS TEXT) legajo,TRIM(pallet) pallet
               FROM lab_palets_recepcion_division
               WHERE fecha BETWEEN ? AND ?
                 AND TRIM(COALESCE(pallet,'')) NOT IN ('','0','*','-')""",
            (PERIOD_START, PERIOD_END),
        ):
            if row["fecha"] in days:
                labels[(str(row["legajo"]), row["fecha"])]["etiquetas"] += 1
        params = [dict(row) for row in connection.execute(
            """SELECT turno,uc_por_operario,factor_ausentismo,premio_grupal
               FROM lab_parametro_grupal WHERE activo=1 AND sector=? AND funcion_legajero=?
                 AND operacion_medible=? AND COALESCE(division_madre,'')=?""",
            PROFILE_KEY,
        )]
        return cache["calculado_at"], roster, daily, labels, params
    finally:
        connection.close()


def _sheet_chunk(html: str, ident: str):
    sections = list(re.finditer(r'<section\b[^>]*\bclass="[^"]*\bsheet\b[^"]*"[^>]*>', html, re.S))
    index = next((i for i, match in enumerate(sections)
                  if re.search(r'\bid="' + re.escape(ident) + r'"', match.group(0))), None)
    if index is None:
        raise RuntimeError(f"No se encontró la filmina {ident}.")
    start = sections[index].start()
    main_end = html.find('</main>', sections[index].end())
    next_sheet = sections[index + 1].start() if index + 1 < len(sections) else -1
    end = next_sheet if next_sheet >= 0 and (main_end < 0 or next_sheet < main_end) else main_end
    # Some callers (the cover renderer) return one standalone sheet without a main wrapper.
    if end < 0:
        end = len(html)
    return start, end, html[start:end]


def _replace_sheet(html: str, rendered: str, ident: str) -> str:
    start, end, _ = _sheet_chunk(html, ident)
    _, _, chunk = _sheet_chunk(rendered, ident)
    return html[:start] + chunk + html[end:]


def _replace_dialog(html: str, rendered: str, ident: str) -> str:
    replacement_matches = _actual_dialog_matches(rendered)
    replacement_match = next((m for m in replacement_matches if m.group('ident') == ident), None)
    if replacement_match is None:
        raise RuntimeError(f"No se encontró el modal {ident}.")
    replacement = rendered[replacement_match.start():replacement_match.end()]
    matches = [m for m in _actual_dialog_matches(html) if m.group('ident') == ident]
    if not matches:
        raise RuntimeError(f"No se encontró el modal {ident}.")
    for match in reversed(matches):
        html = html[:match.start()] + replacement + html[match.end():]
    return html


def _replace_dialog_group(html: str, rendered: str, prefix: str) -> str:
    current = [match for match in _actual_dialog_matches(html) if match.group('ident').startswith(prefix)]
    replacement = [match for match in _actual_dialog_matches(rendered) if match.group('ident').startswith(prefix)]
    if not current or not replacement:
        raise RuntimeError(f"No se encontraron los diálogos {prefix}.")
    start = current[0].start()
    for match in reversed(current):
        html = html[:match.start()] + html[match.end():]
    return html[:start] + "\n".join(rendered[match.start():match.end()] for match in replacement) + html[start:]


def _actual_dialog_matches(html: str):
    """Locate DOM dialogs while ignoring strings containing markup inside scripts."""
    masked = list(html)
    for script in re.finditer(r'<script\b[^>]*>.*?</script\s*>', html, re.I | re.S):
        masked[script.start():script.end()] = ' ' * (script.end() - script.start())
    safe = ''.join(masked)
    return list(re.finditer(r'<dialog\b[^>]*\bid="(?P<ident>[^"]+)"[^>]*>.*?</dialog\s*>', safe, re.I | re.S))


def _replace_script(html: str, rendered: str, ident: str) -> str:
    pattern = re.compile(r'(<script id="' + re.escape(ident) + r'"[^>]*>).*?(</script>)', re.S)
    current = pattern.search(html)
    replacement = pattern.search(rendered)
    if not current or not replacement:
        raise RuntimeError(f"No se encontró el payload {ident}.")
    return html[:current.start()] + replacement.group(0) + html[current.end():]


def merge_reception_into_approved(approved: str, rendered: str) -> str:
    """Keep the approved deck's layout and interactions; transplant only Recepción data/views."""
    html = approved
    for ident in ("base-secos-recepcion", "secos-recepcion"):
        html = _replace_sheet(html, rendered, ident)
    for ident in (
        "detalle-perfil-7", "detalle-escala-perfil-7", "detalle-poly-summary-perfil-7",
        "detalle-poly-summary-secos-recepcion", "detalle-nomina-resumen-secos-recepcion",
        "nomina-perfil-7",
    ):
        html = _replace_dialog(html, rendered, ident)
    # The productive cohort changes the five largest gain/loss examples; replace
    # the corresponding evidence dialogs as a set to keep every button target valid.
    html = _replace_dialog_group(html, rendered, "detalle-caso-perfil-7-")
    # Merge only Recepción Secos into the current comparison deck. This keeps
    # both NOA Armado alternatives (850 and 800) and all their data intact.
    def script_payload(text: str, ident: str) -> str:
        match = re.search(r'(<script id="' + re.escape(ident) + r'"[^>]*>)(.*?)(</script>)', text, re.S)
        if not match:
            raise RuntimeError(f"No se encontró el payload {ident}.")
        return match.group(2)

    # The transplanted receipt sheet carries a small report payload of its own;
    # start the portfolio summary from the original complete deck instead.
    current_report = json.loads(script_payload(approved, "report-data"))
    new_report = json.loads(script_payload(rendered, "report-data"))
    new_profile = next((p for p in new_report.get("perfiles", []) if p.get("id") == PROFILE_ID), None)
    if new_profile is None:
        raise RuntimeError("No se encontró el perfil recalculado de Recepción Secos.")
    current_profiles = {p.get("id"): i for i, p in enumerate(current_report.get("perfiles", []))}
    if PROFILE_ID not in current_profiles:
        raise RuntimeError("La presentación actual no contiene Recepción Secos.")
    current_report["perfiles"][current_profiles[PROFILE_ID]] = new_profile
    if "marca_nomina_recepcion_secos" in new_report:
        current_report["marca_nomina_recepcion_secos"] = new_report["marca_nomina_recepcion_secos"]
    new_summaries = {item.get("id"): item for item in new_report.get("escenarios_bolsa", [])}
    current_report["escenarios_bolsa"] = [
        new_summaries.get(item.get("id"), item) if item.get("id") == "secos-recepcion" else item
        for item in current_report.get("escenarios_bolsa", [])
    ]
    current_report["generado"] = new_report.get("generado", current_report.get("generado"))

    current_payroll = json.loads(gzip.decompress(base64.b64decode(script_payload(approved, "payroll-report-data"))).decode("utf-8"))
    new_payroll = json.loads(gzip.decompress(base64.b64decode(script_payload(rendered, "payroll-report-data"))).decode("utf-8"))
    if PROFILE_ID not in new_payroll:
        raise RuntimeError("No se encontró la nómina recalculada de Recepción Secos.")
    current_payroll[PROFILE_ID] = new_payroll[PROFILE_ID]

    def update_all_payloads(text: str, ident: str, update, encode) -> str:
        pattern = re.compile(r'(<script id="' + re.escape(ident) + r'"[^>]*>)(.*?)(</script>)', re.S)
        matches = list(pattern.finditer(text))
        if not matches:
            raise RuntimeError(f"No se encontró el payload {ident}.")
        for match in reversed(matches):
            payload = encode(update(match.group(2)))
            text = text[:match.start()] + match.group(1) + payload + match.group(3) + text[match.end():]
        return text

    def update_report_payload(payload: str) -> str:
        data = json.loads(payload)
        indices = {p.get("id"): i for i, p in enumerate(data.get("perfiles", []))}
        if PROFILE_ID in indices:
            data["perfiles"][indices[PROFILE_ID]] = new_profile
        if "marca_nomina_recepcion_secos" in new_report:
            data["marca_nomina_recepcion_secos"] = new_report["marca_nomina_recepcion_secos"]
        summaries = {item.get("id"): item for item in new_report.get("escenarios_bolsa", [])}
        data["escenarios_bolsa"] = [
            summaries.get(item.get("id"), item) if item.get("id") == "secos-recepcion" else item
            for item in data.get("escenarios_bolsa", [])
        ]
        data["generado"] = new_report.get("generado", data.get("generado"))
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    def update_payroll_payload(payload: str) -> str:
        data = json.loads(gzip.decompress(base64.b64decode(payload)).decode("utf-8"))
        if PROFILE_ID in data:
            data[PROFILE_ID] = new_payroll[PROFILE_ID]
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    html = update_all_payloads(
        html, "report-data", update_report_payload,
        lambda payload: payload.replace("<", "\\u003c"),
    )
    html = update_all_payloads(
        html, "payroll-report-data", update_payroll_payload,
        lambda payload: base64.b64encode(gzip.compress(payload.encode("utf-8"), compresslevel=6, mtime=0)).decode("ascii"),
    )

    # Update the cover using the retained 850-based portfolio plus the revised
    # Recepción profile; do not let the alternate NOA profile count twice.
    cover_report = dict(current_report, perfiles=[p for p in current_report["perfiles"] if p.get("id") != "perfil-18"])
    cover_html = compact.cover(cover_report, impact.number)
    html = _replace_sheet(html, cover_html, "portada-visual")

    badge_css = ("\n.tag-payroll-mark{display:inline-flex;flex-direction:column;gap:3px;padding:5px 8px;"
                 "border-radius:6px;font-size:11px;font-weight:700;line-height:1.25;white-space:normal}"
                 ".tag-payroll-mark small{font-size:10px;font-weight:500}"
                 ".tag-payroll-productive{background:#e7f4ef;color:#176b55;border:1px solid #a8d6c2}"
                 ".tag-payroll-attached{background:#f4f0e9;color:#775c32;border:1px solid #dcc9a6}\n")
    if ".tag-payroll-mark{" not in html:
        html = html.replace("</style>", badge_css + "</style>", 1)
    # Keep every participation chart clear of its heading and remove the dense
    # explanatory paragraph from the visible slide (the logic is documented in
    # the dialog and in the report methodology).
    html = re.sub(r'<p>Polivalencia = jornadas con pago de polivalencia;.*?Ausencias y jornadas sin base no cuentan\.</p>', '', html, flags=re.S)
    html = html.replace(
        ".integrated-sheet .integrated-participation .pilot-bars{height:155px}",
        ".integrated-sheet .integrated-participation .pilot-bars{height:155px;margin-top:18px}",
    )
    return html


def mark_cohort(profile: dict, payroll: dict, labels: dict, days: list[str]):
    all_persons = {str(person["legajo"]): person for person in profile["piloto_legajos"]}
    if len(all_persons) != 25 or not EXCLUDED_LEGAJOS.issubset(all_persons):
        raise RuntimeError("La nómina base de Recepción Secos cambió; se cancela la exclusión del escenario.")
    if any(len(person["dias"]) != len(days) for person in all_persons.values()):
        raise RuntimeError("La nómina base de Recepción Secos cambió; se cancela la marca automática.")
    for legajo in EXCLUDED_LEGAJOS:
        count = sum(values["etiquetas"] for (person, _), values in labels.items() if person == legajo)
        days_count = sum(values["etiquetas"] > 0 for (person, _), values in labels.items() if person == legajo)
        if count != 1 or days_count != 1:
            raise RuntimeError("El registro de actividad mínima cambió; se cancela la exclusión del escenario.")
    persons = {legajo: person for legajo, person in all_persons.items() if legajo not in EXCLUDED_LEGAJOS}
    label_by_person = Counter()
    label_days_by_person = Counter()
    for (legajo, fecha), values in labels.items():
        if legajo in persons:
            label_by_person[legajo] += values["etiquetas"]
            label_days_by_person[legajo] += int(values["etiquetas"] > 0)

    # Confirm that the valid physical label register and PV cache agree at the
    # employee/day level before using the label flag to change the denominator.
    mismatches = []
    for legajo, person in persons.items():
        for day in person["dias"]:
            expected = labels.get((legajo, day["fecha"]), {}).get("etiquetas", 0)
            if abs(float(day.get("uc") or 0) - expected) > 1e-6:
                mismatches.append((legajo, day["fecha"], day.get("uc"), expected))
    if mismatches:
        raise RuntimeError(f"Etiquetas físicas y unidades PV no concilian: {mismatches[:5]}")

    productive = {legajo for legajo in persons if label_by_person[legajo] > 10}
    attached = set(persons) - productive
    if len(productive) != 15 or len(attached) != 9:
        raise RuntimeError(f"Cambió el resultado de la clasificación: {len(productive)} productivos / {len(attached)} atados.")
    cases = sorted((legajo, label_by_person[legajo]) for legajo in productive)
    minimum = min(count for _, count in cases)
    minimum_ids = [legajo for legajo, count in cases if count == minimum]
    profile["nomina_productiva"] = {
        "regla": "Más de 10 etiquetas físicas válidas en días hábiles del período; etiquetas no vacías, distintas de 0, * o -, tomadas de lab_palets_recepcion_division.",
        "productivos": len(productive),
        "atados": len(attached),
        "etiquetas_productivas": sum(label_by_person[legajo] for legajo in productive),
        "dias_con_etiqueta": sum(label_days_by_person[legajo] for legajo in productive),
        "legajos_productivos": sorted(productive, key=lambda value: int(value)),
        "legajos_atados": sorted(attached, key=lambda value: int(value)),
        "etiquetas_por_legajo": {legajo: label_by_person[legajo] for legajo in sorted(persons, key=lambda value: int(value))},
        "dias_etiqueta_por_legajo": {legajo: label_days_by_person[legajo] for legajo in sorted(persons, key=lambda value: int(value))},
        "caso_minimo": ", ".join(minimum_ids),
        "etiquetas_minimo": minimum,
        "conciliacion_etiquetas_cache": "OK · etiquetas físicas válidas = unidades del cache PV por legajo y día hábil.",
    }
    for row in payroll.get(PROFILE_ID, []):
        id_ = str(row.get("legajo") or "")
        row["marca_nomina"] = id_ in productive
        row["etiquetas_validas"] = label_by_person[id_]
        row["dias_con_etiqueta"] = label_days_by_person[id_]
    payroll[PROFILE_ID] = [row for row in payroll.get(PROFILE_ID, [])
                           if str(row.get("legajo") or "") not in EXCLUDED_LEGAJOS]
    profile["piloto_legajos"] = [persons[legajo] for legajo in sorted(productive, key=lambda value: int(value))]
    profile["actual_centavos"] = sum(sum(day["actual"] for day in persons[legajo]["dias"]) for legajo in productive)
    profile["personas"] = len(productive)
    return productive, attached, label_by_person, label_days_by_person


def recalculate_group(profile: dict, roster: list[dict], daily: list[dict], productive: set[str], days: list[str]):
    objective = float(profile["objetivo"])
    factor = float(profile["factor"])
    award_cents = int(round(float(profile["premio_grupal"]) * 100))
    daily_source = {(row["fecha"], str(row.get("turno") or "")): row for row in daily}
    by_shift = defaultdict(list)
    for row in roster:
        by_shift[(row["fecha"], str(row.get("turno") or ""))].append(row)

    original_errors = []
    recalculated = {}
    for key, all_rows in by_shift.items():
        source = daily_source[key]
        original_base = sum(bool(row.get("integra_meta")) for row in all_rows)
        original_production = sum(float(row.get("uc_computables") or 0) for row in all_rows)
        if abs(original_base - float(source.get("nomina_computable") or 0)) > 1e-6 or abs(original_production - float(source.get("uc_computables") or 0)) > 1e-6:
            original_errors.append((key, original_base, source.get("nomina_computable"), original_production, source.get("uc_computables")))
        kept = [row for row in all_rows if str(row.get("legajo")) in productive]
        base = sum(bool(row.get("integra_meta")) for row in kept)
        production = sum(float(row.get("uc_computables") or 0) for row in kept)
        evaluable = bool(source.get("evaluable") and source.get("parametro_configurado") and base > 0)
        target = base * objective * (1 - factor / 100)
        passes = bool(evaluable and production > target)
        recalculated[key] = {
            "base": base, "produccion": production, "objetivo": objective,
            "factor": factor, "meta": target, "evaluable": evaluable,
            "cumple": passes, "filas": kept, "original": source,
        }
    if original_errors:
        raise RuntimeError(f"Los campos de detalle no reproducen el resumen diario actual: {original_errors[:4]}")

    person_days = {(str(person["legajo"]), day["fecha"], str(day["turno"])): day
                   for person in profile["piloto_legajos"] for day in person["dias"]}
    cache_by_key = {(str(row["legajo"]), row["fecha"], str(row.get("turno") or "")): row for row in roster}
    for key, result in recalculated.items():
        date_, turn = key
        for row in result["filas"]:
            legajo = str(row["legajo"])
            day = person_days.get((legajo, date_, turn))
            if day is None:
                continue
            eligible = bool(row.get("beneficiario"))
            group_paid = bool(result["cumple"] and eligible)
            day["grupal"] = award_cents if group_paid else 0
            day["falta_grupal"] = bool(eligible and result["evaluable"] and not result["cumple"] and not row.get("es_polivalencia"))
            day["grupal_potencial"] = award_cents if day["falta_grupal"] else 0
            day["estado"] = "Supera la meta" if result["cumple"] else ("No supera la meta" if result["evaluable"] else "Sin evaluación")

    consolidated = []
    total_days = len(days)
    for day in days:
        day_rows = [(key, value) for key, value in recalculated.items() if key[0] == day]
        valid = [value for _, value in day_rows if value["evaluable"]]
        divisor = sum(value["base"] * (1 - factor / 100) for value in valid)
        production = sum(value["produccion"] for value in valid)
        consolidated.append({"fecha": day, "base": divisor, "produccion": production,
                             "uc": production / divisor if divisor else None,
                             "cumple": bool(divisor and production > objective * divisor)})
    values = sorted((row["uc"] for row in consolidated if row["uc"] is not None), reverse=True)
    references = []
    for pct in (25, 50, 75):
        target_days = (total_days * pct + 99) // 100
        threshold = math.ceil(values[target_days - 1]) - 1 if target_days <= len(values) else None
        if threshold is not None and threshold <= 0:
            threshold = None
        earned = sum(1 for row in consolidated if row["base"] > 0 and row["produccion"] > (threshold or 0) * row["base"]) if threshold else 0
        references.append({"pct": pct, "dias_objetivo": target_days, "umbral": threshold, "dias_logrados": earned})
    profile["diario"] = consolidated
    profile["valores"] = values
    profile["con_base"] = len(values)
    profile["cumple"] = sum(row["cumple"] for row in consolidated)
    profile["referencias"] = references

    # Rebuild day/team figures embedded in the detailed payroll modal.
    shifts = {}
    for key, result in recalculated.items():
        date_, turn = key
        rows = result["filas"]
        original_rows = by_shift[key]
        summary = {
            "nomina_total": len(rows),
            "nomina_computable": result["base"],
            "presentes": sum(row.get("asistencia") == "Presente" and row.get("motivo_inclusion") != "Presente sin actividad productiva" for row in rows),
            "ausentes_permitidos": sum(bool(row.get("ausencia_permitida")) for row in rows),
            "polivalentes": sum(bool(row.get("es_polivalencia")) for row in rows),
            "produccion": result["produccion"], "meta": result["meta"],
            "objetivo": objective, "cumple": result["cumple"],
            "evaluable": result["evaluable"],
            "premio_beneficiario_centavos": 0,
        }
        paid = [person_days[(str(row["legajo"]), date_, turn)]["grupal"] for row in rows
                if (str(row["legajo"]), date_, turn) in person_days and person_days[(str(row["legajo"]), date_, turn)]["grupal"]]
        summary["premio_beneficiario_centavos"] = paid[0] if paid else 0
        shifts[key] = (summary, rows, original_rows)
    return recalculated, shifts, cache_by_key


def patch_payroll_modal(payroll: dict, profile: dict, shifts: dict, cache_by_key: dict):
    day_by_person = {(str(person["legajo"]), row["fecha"], str(row["turno"])): row
                     for person in profile["piloto_legajos"] for row in person["dias"]}
    productive = set(profile["nomina_productiva"]["legajos_productivos"])
    for row in payroll.get(PROFILE_ID, []):
        person, date_, turn = str(row.get("legajo") or ""), row.get("fecha"), str(row.get("turno") or "")
        key = (date_, turn)
        day = day_by_person.get((person, date_, turn))
        raw = cache_by_key.get((person, date_, turn))
        summary = shifts.get(key, ({}, [], []))[0]
        row["grupo"] = deepcopy(summary)
        row["marca_nomina"] = person in productive
        row["produccion"] = float(raw.get("uc_brutas") or 0) if raw and person in productive else 0
        row["produccion_computable"] = float(raw.get("uc_computables") or 0) if raw and person in productive else 0
        row["aplica_grupo"] = bool(day and day.get("evaluado"))
        row["cobra_grupal"] = bool(day and day.get("grupal"))
        row["pago_grupal_centavos"] = int(day.get("grupal") or 0) if day else 0
        row["nivel_individual"] = int(day.get("nivel") or 0) if day else 0
        row["pago_individual_centavos"] = int(day.get("individual") or 0) if day else 0
        row["pago_polivalencia_centavos"] = int(day.get("polivalencia") or 0) if day else 0
        row["etiquetas_validas"] = profile["nomina_productiva"]["etiquetas_por_legajo"].get(person, 0)
        row["dias_con_etiqueta"] = profile["nomina_productiva"]["dias_etiqueta_por_legajo"].get(person, 0)
        row["inclusion"] = "Incluido en nómina productiva" if person in productive else "Nómina atada · sin etiqueta física válida"


def main():
    import math

    if not LATEST_HTML.exists():
        raise FileNotFoundError(LATEST_HTML)
    report = impact.analyze("2026-08-01", "2026-09-30")
    original_source = deck.PAYROLL_SOURCE
    deck.PAYROLL_SOURCE = LATEST_HTML
    try:
        payroll = deck.cached_payroll_payload()
    finally:
        deck.PAYROLL_SOURCE = original_source
    if not payroll or len(payroll.get(PROFILE_ID, [])) != 25 * 43:
        raise RuntimeError("No se encontró el detalle completo de nómina (25 legajos × 43 días) en la versión base.")
    days = weekday_calendar()
    cache_stamp, roster, daily, labels, params = read_source_rows(set(days))
    profile = next(row for row in report["perfiles"] if row["id"] == PROFILE_ID)
    if len(params) != 3 or {float(row["uc_por_operario"]) for row in params} != {100.0} or {float(row["factor_ausentismo"]) for row in params} != {5.0}:
        raise RuntimeError("Cambió el umbral/factor actual de Recepción Secos; se cancela el escenario.")
    productive, attached, _label_counts, _label_days = mark_cohort(profile, payroll, labels, days)
    recalculated, shifts, cache_by_key = recalculate_group(profile, roster, daily, productive, days)

    report["marca_nomina_recepcion_secos"] = {
        **profile["nomina_productiva"],
        "perfil": PROFILE_KEY,
        "cache_fuente": cache_stamp,
        "modifica_legajero_maestro": False,
        "modifica_cache": False,
        "metodo": "Cohorte productiva = más de 10 etiquetas físicas válidas en días hábiles del período. Grupo recalculado por turno sobre presentes computables de esa cohorte; umbral vigente 100 palets por operario y factor 5%. Pago actual y propuesta comparados solo para los productivos; la bolsa objetivo es la suma histórica de esos mismos legajos.",
    }
    # The cache-backed poly summary is recalculated after the marked roster is
    # filtered, so any attached-only events do not leak into the new scenario.
    report["escenarios_bolsa"] = deck.apply_budget_neutral_scenario(report)
    patch_payroll_modal(payroll, profile, shifts, cache_by_key)
    impact.attach_polivalency_summaries(report)
    # The analytical roster and its modal include only the 24 modeled legajos.
    report["generado"] = datetime.now(timezone(timedelta(hours=-3))).isoformat()

    original_pages = compact.PAGES
    original_slides = impact.compact_slides
    original_fte = deck.operational_fte_by_profile
    deck.PAYROLL_SOURCE = LATEST_HTML
    render_profiles = [p for p in report["perfiles"] if p.get("id") in {"perfil-4", PROFILE_ID}]
    render_report = dict(report, perfiles=render_profiles)
    render_payroll = {PROFILE_ID: payroll[PROFILE_ID]}
    try:
        compact.PAGES = [page for page in original_pages if page[0] == "secos-recepcion"]
        expected_legajos = sorted(str(p["legajo"]) for p in profile["piloto_legajos"])
        fte_by_profile = None
        if FTE_CHECKPOINT.exists():
            cached_fte = json.loads(FTE_CHECKPOINT.read_text(encoding="utf-8"))
            if cached_fte.get("cache_stamp") == cache_stamp and cached_fte.get("legajos") == expected_legajos:
                fte_by_profile = cached_fte.get("fte_by_profile")
        if fte_by_profile is None:
            fte_by_profile = deck.operational_fte_by_profile(render_report, render_payroll)
            FTE_CHECKPOINT.write_text(json.dumps({"cache_stamp": cache_stamp, "legajos": expected_legajos,
                                                  "fte_by_profile": fte_by_profile}), encoding="utf-8")
        deck.operational_fte_by_profile = lambda *_args, **_kwargs: fte_by_profile
        impact.compact_slides = lambda *_args, **_kwargs: deck.custom_slides(render_report, render_payroll)
        html = impact.render(render_report, compact=True, payroll_details=render_payroll)
    finally:
        impact.compact_slides = original_slides
        deck.operational_fte_by_profile = original_fte
        compact.PAGES = original_pages
        deck.PAYROLL_SOURCE = original_source

    approved = LATEST_HTML.read_text(encoding="utf-8")
    html = merge_reception_into_approved(approved, html)
    OUTPUT_HTML.write_text(html, encoding="utf-8")
    report_payloads = [json.loads(match.group(1)) for match in re.finditer(
        r'<script id="report-data" type="application/json">\s*(.*?)\s*</script>', html, re.S
    )]
    final_report = max(report_payloads, key=lambda data: len(data.get("perfiles", [])))
    OUTPUT_JSON.write_text(json.dumps(final_report, ensure_ascii=False, indent=2), encoding="utf-8")
    FTE_CHECKPOINT.unlink(missing_ok=True)

    summary = next(row for row in report["escenarios_bolsa"] if row["id"] == "secos-recepcion")
    profile_after = next(row for row in report["perfiles"] if row["id"] == PROFILE_ID)
    result = {
        "html": str(OUTPUT_HTML), "json": str(OUTPUT_JSON),
        "productivos": len(productive), "nomina_atada": len(attached),
        "etiquetas_productivas": profile["nomina_productiva"]["etiquetas_productivas"],
        "etiquetas_en_dias_con_etiqueta": profile["nomina_productiva"]["dias_con_etiqueta"],
        "caso_minimo": profile["nomina_productiva"]["caso_minimo"],
        "productividad_base": {"dias_con_base": profile_after["con_base"], "dias_cumple": profile_after["cumple"],
                               "umbral": profile_after["objetivo"], "ref_75": profile_after["referencias"][2]},
        "bolsa_actual_comparable_ars": summary["actual_centavos"] / 100,
        "bolsa_nueva_ars": summary["propuesto_centavos"] / 100,
        "grupal_polivalencia_pct": summary["grupal_mas_polivalencia_pct"],
        "individual_pct": summary["individual_pct"],
        "pago_grupal_ars": summary["grupal_centavos"] / 100,
        "pago_polivalencia_ars": summary["polivalencia_centavos"] / 100,
        "pago_individual_ars": summary["individual_centavos"] / 100,
        "legajos_mas": profile_after["mas"], "legajos_menos": profile_after["menos"],
        "adicional_para_que_nadie_cobre_menos_ars": sum(
            max(0, sum(day["actual"] for day in person["dias"]) -
                sum(day["grupal"] + day["individual"] + day["polivalencia"] for day in person["dias"]))
            for person in profile_after["piloto_legajos"]
        ) / 100,
        "cache_escrito": False,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
