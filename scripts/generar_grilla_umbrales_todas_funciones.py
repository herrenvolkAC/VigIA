from __future__ import annotations

from collections import defaultdict
from html import escape
import json
from pathlib import Path
import sqlite3

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "datos" / "laboratorio_premios.db"
REPORT = ROOT / "outputs" / "grilla_umbrales_nomina_impacto_todas_funciones_20261102_datos.json"
OUT = ROOT / "outputs" / "grilla_umbrales_nomina_impacto_todas_funciones_20261030.html"

# Secos Armado y Clark, y Recepción, se presentan consolidados por división,
# aunque la fuente conserva parámetros por zona.
ROWS = [
    ("Secos", "Armado", [1, 5]),
    ("Secos", "Clark", [2, 6]),
    ("Secos", "Carga + traslado", [3]),
    ("Secos", "Recepción", [4, 7]),
    ("NOA", "Armado", [8]),
    ("NOA", "Clark", [9]),
    ("NOA", "Recepción", [10]),
    ("Secos + NOA", "Control", [17]),
    ("Refrigerados", "Armado · Otras cámaras", [11]),
    ("Refrigerados", "Armado · Congelados (T06)", [12]),
    ("Refrigerados", "Clark · Otras cámaras", [13]),
    ("Refrigerados", "Clark · Congelados", [14]),
    ("Refrigerados", "Carga + traslado", [15]),
    ("Refrigerados", "Recepción", [16]),
]

data = json.loads(REPORT.read_text(encoding="utf-8"))
profiles = {int(p["id"].split("-")[-1]): p for p in data["perfiles"]}
conn = sqlite3.connect(DB)

def dollars_or_number(value: float) -> str:
    return f"{value:,.0f}".replace(",", ".")

items = []
for division, function, profile_ids in ROWS:
    selected = [profiles[i] for i in profile_ids]
    people_days: dict[str, list[dict]] = defaultdict(list)
    for profile in selected:
        for person in profile.get("piloto_legajos", []):
            people_days[str(person["legajo"])].extend(person.get("dias", []))

    more = fewer = equal = 0
    for days in people_days.values():
        actual = sum(float(day.get("actual") or 0) for day in days)
        proposed = sum(float(day.get("grupal") or 0) + float(day.get("individual") or 0)
                       + float(day.get("polivalencia") or 0) for day in days)
        if proposed > actual:
            more += 1
        elif proposed < actual:
            fewer += 1
        else:
            equal += 1

    # Read thresholds from the active internal configuration, not from labels
    # or manually typed values in the HTML.
    group_targets = set()
    scales_by_profile = []
    for profile in selected:
        key = (profile["sector"], profile["funcion"], profile["operacion"], str(profile["division"]))
        group_rows = conn.execute(
            "SELECT DISTINCT uc_por_operario FROM lab_parametro_grupal "
            "WHERE activo=1 AND sector=? AND funcion_legajero=? AND operacion_medible=? AND division_madre=?",
            key,
        ).fetchall()
        if not group_rows:
            raise ValueError(f"Falta umbral grupal activo para {key}")
        group_targets.update(float(row[0]) for row in group_rows)
        scale_rows = conn.execute(
            "SELECT DISTINCT nivel, desde_uc FROM lab_escala_individual_grupal "
            "WHERE activo=1 AND sector=? AND funcion_legajero=? AND operacion_medible=? AND division_madre=? "
            "ORDER BY nivel",
            key,
        ).fetchall()
        if len(scale_rows) != 5 or [int(x[0]) for x in scale_rows] != [1, 2, 3, 4, 5]:
            raise ValueError(f"Escala individual incompleta para {key}: {scale_rows}")
        scales_by_profile.append([float(row[1]) for row in scale_rows])
    if len(group_targets) != 1:
        raise ValueError(f"Targets distintos en fila consolidada {division} · {function}: {group_targets}")
    if any(s != scales_by_profile[0] for s in scales_by_profile[1:]):
        raise ValueError(f"Escalas individuales distintas en fila consolidada {division} · {function}")

    unit = str(selected[0].get("unidad") or "unidades")
    if unit.casefold() in {"palet", "palets", "pallet", "pallets"}:
        unit = "etiquetas"
    target = next(iter(group_targets))
    items.append({
        "division": division,
        "function": function,
        "headcount": len(people_days),
        "unit": unit,
        "thresholds": [target, *scales_by_profile[0]],
        "more": more,
        "fewer": fewer,
        "equal": equal,
    })

conn.close()

body = []
for item in items:
    division_class = {
        "Secos": "secos",
        "NOA": "noa",
        "Refrigerados": "refrigerados",
        "Secos + NOA": "secosnoa",
    }[item["division"]]
    cells = [
        f'<td><span class="division-tag {division_class}">{escape(item["division"])}</span></td>',
        f'<td class="function">{escape(item["function"])}</td>',
        f'<td class="num headcount">{item["headcount"]}</td>',
    ]
    for index, value in enumerate(item["thresholds"]):
        cells.append(f'<td class="num threshold">{dollars_or_number(value)}<small>{escape(item["unit"])}</small></td>')
    cells.extend([
        f'<td class="num impact more">{item["more"]}</td>',
        f'<td class="num impact fewer">{item["fewer"]}</td>',
    ])
    body.append(f'<tr data-division="{escape(item["division"])}">{"".join(cells)}</tr>')

html = f'''<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Umbrales, nómina e impacto por función</title>
<style>
:root{{--ink:#173b50;--muted:#5e7888;--line:#d5e2e9;--bg:#edf3f6;--teal:#128b86;--green:#237653;--red:#a95440}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--ink);font:15px/1.45 "Segoe UI",Arial,sans-serif}}
.top{{background:#fff;border-bottom:1px solid var(--line);padding:25px clamp(20px,4vw,64px) 19px}}
.eyebrow{{font-size:12px;letter-spacing:.12em;text-transform:uppercase;color:var(--teal);font-weight:800}}
h1{{font-size:30px;line-height:1.1;margin:7px 0 8px}}.subtitle{{color:var(--muted);margin:0;max-width:1050px}}
main{{max-width:1660px;margin:24px auto;padding:0 22px 32px}}
.toolbar{{display:flex;gap:12px;align-items:center;justify-content:space-between;flex-wrap:wrap;margin-bottom:14px}}
.filters{{display:flex;gap:9px;align-items:center;flex-wrap:wrap}}
input,select,button{{font:inherit;border:1px solid #c8d9e2;border-radius:9px;padding:10px 13px;background:#fff;color:var(--ink)}}
input{{min-width:min(360px,80vw)}}button{{cursor:pointer;font-weight:650}}button:hover{{border-color:var(--teal);color:var(--teal)}}
.count{{color:var(--muted);font-size:13px}}
.legend{{display:flex;gap:14px;color:var(--muted);font-size:13px;align-items:center}}
.dot{{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:5px}}.dot.up{{background:#3e9273}}.dot.down{{background:#d17a62}}
.table-wrap{{background:#fff;border:1px solid var(--line);border-radius:14px;overflow:auto;box-shadow:0 8px 24px #23465a0b}}
table{{border-collapse:separate;border-spacing:0;width:100%;min-width:1100px}}
thead th{{position:sticky;top:0;background:#173b50;color:#fff;font-size:12px;letter-spacing:.04em;text-transform:uppercase;padding:13px 11px;text-align:left;white-space:nowrap;z-index:1}}
thead th:first-child{{border-radius:13px 0 0 0}}thead th:last-child{{border-radius:0 13px 0 0}}
tbody td{{padding:12px 11px;border-bottom:1px solid #e5edf1;vertical-align:middle;background:#fff}}
tbody tr:hover td{{background:#f5fafb}}tbody tr:last-child td{{border-bottom:0}}
.num{{text-align:center;font-variant-numeric:tabular-nums;font-weight:700;white-space:nowrap}}
.function{{font-weight:700;min-width:210px}}.headcount{{font-size:17px}}
.threshold{{font-size:15px}}.threshold:first-of-type{{background:#f1f7f8}}
.threshold small{{display:block;font-size:10px;color:var(--muted);font-weight:500;margin-top:1px}}
.impact{{font-size:17px}}.impact.more{{color:var(--green);background:#eff8f3}}.impact.fewer{{color:var(--red);background:#fff4f0}}
.division-tag{{display:inline-block;padding:5px 9px;border-radius:999px;font-size:12px;font-weight:800;white-space:nowrap}}
.division-tag.secos{{background:#e1f2ef;color:#116d68}}.division-tag.noa{{background:#fff0d7;color:#885d12}}.division-tag.refrigerados{{background:#e9eafa;color:#51539a}}
.division-tag.secosnoa{{background:#eaf0e3;color:#536c32}}
.notes{{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:16px}}
.note{{background:#fff;border:1px solid var(--line);border-radius:11px;padding:13px 15px;color:var(--muted);font-size:13px}}
.note b{{display:block;color:var(--ink);margin-bottom:4px}}.foot{{font-size:11px;color:#718897;margin:15px 2px}}
.empty{{display:none;text-align:center;padding:26px;color:var(--muted)}}
@media(max-width:700px){{h1{{font-size:24px}}main{{padding:0 12px 22px}}.notes{{grid-template-columns:1fr}}.toolbar{{align-items:stretch}}.filters{{width:100%}}input{{min-width:0;flex:1}}}}
@media print{{body{{background:#fff}}.top{{padding:10px 0}}main{{max-width:none;margin:10px 0;padding:0}}.toolbar button,.toolbar input,.toolbar select{{display:none}}.table-wrap{{overflow:visible;box-shadow:none}}table{{min-width:0;font-size:10px}}thead th,tbody td{{padding:6px 5px}}.notes{{break-inside:avoid}}}}
</style></head>
<body>
<header class="top"><div class="eyebrow">VigIA · Agosto–septiembre 2026</div><h1>Umbrales, nómina e impacto por función</h1>
<p class="subtitle">Grilla consolidada de las funciones medibles. Muestra el objetivo grupal y los cinco umbrales individuales configurados, junto con la cantidad de legajos que cobraría más o menos en el escenario de redistribución de la bolsa.</p></header>
<main>
<div class="toolbar"><div class="filters"><input id="search" type="search" placeholder="Buscar división o función…" aria-label="Buscar función">
<select id="division" aria-label="Filtrar división"><option value="">Todas las divisiones</option><option>Secos</option><option>NOA</option><option>Secos + NOA</option><option>Refrigerados</option></select>
<button type="button" onclick="window.print()">Imprimir</button><span class="count" id="count">{len(items)} funciones</span></div>
<div class="legend"><span><i class="dot up"></i>Cobraría más</span><span><i class="dot down"></i>Cobraría menos</span></div></div>
<div class="table-wrap"><table id="grid"><thead><tr><th>División</th><th>Función</th><th>Nómina</th><th>Umbral grupal</th><th>N1</th><th>N2</th><th>N3</th><th>N4</th><th>N5</th><th>Legajos +</th><th>Legajos −</th></tr></thead>
<tbody>{''.join(body)}</tbody></table><div class="empty" id="empty">No hay funciones que coincidan con la búsqueda.</div></div>
<section class="notes"><div class="note"><b>Cómo leer los umbrales</b>Los valores son unidades de producción por operario y día: bultos, pallets o PLUs según la función. El grupal habilita el premio grupal; N1–N5 son los objetivos de la escala individual.</div>
<div class="note"><b>Cómo leer el impacto</b>Más/menos compara el pago nuevo con el actual para el período agosto–septiembre, en el escenario con bolsa neutral y reparto objetivo 60% grupal más polivalencia / 40% individual. Es una simulación, no un pago aplicado.</div></section>
<p class="foot">Nómina = legajos incluidos en el escenario por función. Secos Armado y Clark consolidan Zonas 1 y 2; en Recepción Secos se incluyen únicamente legajos con más de 10 etiquetas físicas válidas en el período. NOA Clamp conserva el tratamiento configurado junto con Clark; camada no se separa como función adicional. Configuración interna consultada: 30/10/2026.</p>
</main>
<script>
const search=document.getElementById('search'), division=document.getElementById('division'), rows=[...document.querySelectorAll('#grid tbody tr')], count=document.getElementById('count'), empty=document.getElementById('empty');
function filterRows(){{const q=search.value.trim().toLocaleLowerCase('es'),d=division.value;let n=0;for(const r of rows){{const ok=(!d||r.dataset.division===d)&&(!q||r.textContent.toLocaleLowerCase('es').includes(q));r.hidden=!ok;if(ok)n++}}count.textContent=`${{n}} de ${{rows.length}} funciones`;empty.style.display=n?'none':'block'}}
search.addEventListener('input',filterRows);division.addEventListener('change',filterRows);
</script></body></html>'''

OUT.write_text(html, encoding="utf-8")
print(OUT)
print(f"funciones={len(items)} headcounts={[x['headcount'] for x in items]}")
print(f"more={sum(x['more'] for x in items)} fewer={sum(x['fewer'] for x in items)} equal={sum(x['equal'] for x in items)}")
