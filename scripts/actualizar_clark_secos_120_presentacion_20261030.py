from __future__ import annotations
import asyncio, gzip, json, sqlite3, sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))
import routers.estudio_premios_productividad as study
import generar_informe_gerencial_umbrales as impact
import generar_presentacion_productividad_y_premio_por_funcion as deck

DB = ROOT / 'datos' / 'laboratorio_premios.db'
PERIOD = ('2026-08-01', '2026-09-30')
SOURCE = ROOT / 'outputs' / 'presentacion_productividad_y_premio_por_funcion_agosto_septiembre_2026_completa_ajustada_20261029.html'
STAMP = datetime.now().strftime('%Y%m%d_%H%M%S')
OUT_HTML = ROOT / 'outputs' / f'presentacion_productividad_y_premio_por_funcion_agosto_septiembre_2026_clark_secos_120_{STAMP}.html'
OUT_JSON = OUT_HTML.with_suffix('.json')
BACKUP = ROOT / 'outputs' / f'backup_clark_secos_pre_120_{STAMP}.json.gz'
KEYS = [
 ('CD-SECOS - ZONA 1', 'AUTOELEVADORISTA', 'CLARK', '1'),
 ('CD-SECOS - ZONA 2', 'AUTOELEVADORISTA', 'CLARK', '1'),
]
TARGET = 120

async def admin(_request):
    return {'role': 'admin', 'device_status': 'approved'}

def read_and_snapshot():
    db=sqlite3.connect(DB); db.row_factory=sqlite3.Row
    try:
        db.execute('BEGIN')
        params=[dict(r) for r in db.execute("""SELECT * FROM lab_parametro_grupal
          WHERE activo=1 AND UPPER(TRIM(operacion_medible))='CLARK' AND sector LIKE 'CD-SECOS%' ORDER BY sector,turno""")]
        by={(r['sector'],r['funcion_legajero'],r['operacion_medible'].strip().upper(),str(r['division_madre'])):r for r in params}
        for k in KEYS:
            rows=[r for r in params if (r['sector'],r['funcion_legajero'],r['operacion_medible'].strip().upper(),str(r['division_madre']))==k]
            if sorted(str(r['turno']) for r in rows)!=['1','2','3'] or {float(r['uc_por_operario']) for r in rows}!={118.0}:
                raise RuntimeError(f'Configuración inesperada para {k}: {rows}')
        scales=[dict(r) for r in db.execute("""SELECT * FROM lab_escala_individual_grupal WHERE activo=1
          AND UPPER(TRIM(operacion_medible))='CLARK' AND sector LIKE 'CD-SECOS%' ORDER BY sector,turno,nivel""")]
        if len(scales)!=30:
            raise RuntimeError(f'Se esperaban 30 escalas (2 zonas × 3 turnos × 5 niveles), hay {len(scales)}')
        cache=db.execute("SELECT * FROM lab_calculo_grupal_cache WHERE fecha_desde='20260801' AND fecha_hasta='20260930'").fetchone()
        if not cache: raise RuntimeError('No existe cache grupal agosto-septiembre')
        eval_rows=[dict(r) for r in db.execute("""SELECT * FROM lab_evaluacion_premio
          WHERE fecha BETWEEN '20260801' AND '20260930' AND UPPER(TRIM(operacion_premio))='CLARK'
            AND sector LIKE 'CD-SECOS%' ORDER BY fecha,legajo,sector""")]
        obj={'capturado_at':datetime.now().astimezone().isoformat(timespec='seconds'),
             'parametros':params,'escalas_clark_secos':scales,'evaluaciones_clark_secos':eval_rows,
             'cache_grupal':dict(cache)}
        BACKUP.parent.mkdir(exist_ok=True)
        BACKUP.write_bytes(gzip.compress(json.dumps(obj,ensure_ascii=False,separators=(',',':')).encode(),compresslevel=6,mtime=0))
        db.commit()
        return params,scales,dict(cache),len(eval_rows)
    finally: db.close()

def update_config():
    params,old_scales,old_cache,old_eval_count=read_and_snapshot()
    db=sqlite3.connect(DB); db.row_factory=sqlite3.Row
    try:
        db.execute('BEGIN IMMEDIATE')
        run=datetime.now().astimezone().isoformat(timespec='seconds')
        prior={'run':run,'period':PERIOD,'source_html':str(SOURCE),'backup_file':str(BACKUP),
               'target':TARGET,'previous_cache_stamp':old_cache['calculado_at'],
               'old_parameters':params,'old_scales':old_scales,'old_evaluations_clark_secos':old_eval_count,
               'preserved_award_values':True}
        db.execute("INSERT INTO lab_ajuste_umbral_auditoria(ejecucion,tipo,payload_json) VALUES(?,?,?)",
                   (run,'clark_secos_120_antes',json.dumps(prior,ensure_ascii=False,separators=(',',':'))))
        for sector,function,operation,division in KEYS:
            cur=db.execute("""UPDATE lab_parametro_grupal SET uc_por_operario=?,updated_at=CURRENT_TIMESTAMP
              WHERE activo=1 AND sector=? AND funcion_legajero=? AND UPPER(TRIM(operacion_medible))=?
                AND COALESCE(division_madre,'')=?""",(TARGET,sector,function,operation,division))
            if cur.rowcount!=3: raise RuntimeError(f'Actualizados {cur.rowcount} parámetros para {sector}; esperaba 3.')
            tranches=study._tramos_individuales_desde_porcentajes(TARGET,[10,5,10,15,20])
            for tranche in tranches:
                level=int(tranche['nivel'])
                cur=db.execute("""UPDATE lab_escala_individual_grupal SET desde_uc=?,hasta_uc=?,pct_sobre_anterior=?,updated_at=CURRENT_TIMESTAMP
                  WHERE activo=1 AND sector=? AND funcion_legajero=? AND UPPER(TRIM(operacion_medible))=?
                    AND COALESCE(division_madre,'')=? AND nivel=?""",
                    (tranche['desde_uc'],tranche['hasta_uc'],tranche['pct_sobre_anterior'],sector,function,operation,division,level))
                if cur.rowcount!=3: raise RuntimeError(f'Nivel {level} actualizado {cur.rowcount} veces para {sector}; esperaba 3.')
        db.commit()
        return {'audit_at':run,'previous_cache_stamp':old_cache['calculado_at'],
                'individual_thresholds':[x['desde_uc'] for x in study._tramos_individuales_desde_porcentajes(TARGET,[10,5,10,15,20])],
                'previous_individual_rows_clark':old_eval_count,'backup':str(BACKUP)}
    except Exception:
        db.rollback(); raise
    finally: db.close()

async def main():
    if not SOURCE.exists(): raise FileNotFoundError(SOURCE)
    study._admin=admin
    applied=update_config()
    group=await study.calculo_grupal(None, *PERIOD)
    individual=await study.recalcular_individual(None, *PERIOD)
    report=impact.analyze(*PERIOD)
    clark=[p for p in report['perfiles'] if p.get('operacion')=='CLARK' and p.get('sector','').startswith('CD-SECOS')]
    if len(clark)!=2 or {float(p['objetivo']) for p in clark}!={120.0}:
        raise RuntimeError(f'El análisis no refleja Clark Secos 120: {[(p.get("sector"),p.get("objetivo")) for p in clark]}')
    db=sqlite3.connect(DB); db.row_factory=sqlite3.Row
    try:
        cache=dict(db.execute("SELECT * FROM lab_calculo_grupal_cache WHERE fecha_desde='20260801' AND fecha_hasta='20260930'").fetchone())
        params=[dict(r) for r in db.execute("""SELECT sector,turno,uc_por_operario FROM lab_parametro_grupal
          WHERE activo=1 AND UPPER(TRIM(operacion_medible))='CLARK' AND sector LIKE 'CD-SECOS%' ORDER BY sector,turno""")]
        scale=[dict(r) for r in db.execute("""SELECT sector,turno,nivel,desde_uc,hasta_uc,premio FROM lab_escala_individual_grupal
          WHERE activo=1 AND UPPER(TRIM(operacion_medible))='CLARK' AND sector LIKE 'CD-SECOS%' ORDER BY sector,turno,nivel""")]
        total_eval=int(db.execute("SELECT COUNT(*) FROM lab_evaluacion_premio WHERE fecha BETWEEN '20260801' AND '20260930'").fetchone()[0])
    finally: db.close()
    if cache['calculado_at']==applied['previous_cache_stamp']: raise RuntimeError('La cache grupal no se actualizó.')
    if len(params)!=6 or {float(r['uc_por_operario']) for r in params}!={120.0}: raise RuntimeError('Parámetros finales de Clark Secos no concilian.')
    expected=applied['individual_thresholds']
    for r in scale:
        if float(r['desde_uc'])!=expected[int(r['nivel'])-1]: raise RuntimeError(f'Umbral de nivel individual incorrecto: {r}')
    old=(deck.PAYROLL_SOURCE,deck.HTML_OUT,deck.JSON_OUT,set(deck.PAYROLL_EXCLUDE_PROFILES),deck.cached_payroll_payload)
    try:
        deck.PAYROLL_SOURCE=SOURCE
        deck.HTML_OUT=OUT_HTML; deck.JSON_OUT=OUT_JSON
        deck.PAYROLL_EXCLUDE_PROFILES={'perfil-18'}
        # Rebuild day-level employee details from the recalculated cache instead of reusing stale details.
        deck.cached_payroll_payload=lambda: None
        deck.main()
    finally:
        deck.PAYROLL_SOURCE,deck.HTML_OUT,deck.JSON_OUT,deck.PAYROLL_EXCLUDE_PROFILES,deck.cached_payroll_payload=old
    final_report=json.loads(OUT_JSON.read_text(encoding='utf-8'))
    scenarios=final_report.get('escenarios_bolsa',[])
    if len(final_report.get('perfiles',[]))!=17 or len(scenarios)!=14:
        raise RuntimeError(f'HTML data incompleto: perfiles={len(final_report.get("perfiles",[]))}, escenarios={len(scenarios)}')
    if any(int(s['propuesto_centavos'])!=int(s['actual_centavos']) for s in scenarios):
        raise RuntimeError('Al menos una función no cerró la bolsa con delta cero.')
    html=OUT_HTML.read_text(encoding='utf-8')
    if len(__import__('re').findall(r'class="sheet ',html))<28 or 'payroll-report-data' not in html:
        raise RuntimeError('El HTML final no conserva todas las hojas o los modales de nómina.')
    result={'ok':True,'periodo':PERIOD,'html':str(OUT_HTML),'json':str(OUT_JSON),'backup':str(BACKUP),
      'perfiles':len(final_report['perfiles']),'escenarios':len(scenarios),'hojas_html':len(__import__('re').findall(r'class="sheet ',html)),
      'bolsa_delta_total_centavos':sum(int(s['propuesto_centavos'])-int(s['actual_centavos']) for s in scenarios),
      'clark_secos':{'objetivo':120,'niveles_individuales_desde':expected,
        'niveles_por_turno_y_zona':len(scale),'premios_individuales_preservados':True,
        'perfiles':[{'sector':p['sector'],'objetivo':p['objetivo'],'dias_cumple':p['cumple'],'dias':p['dias'],
                     'actual_centavos':p['actual_centavos'],'propuesto_centavos':p['nuevo_centavos'],
                     'legajos_mas':p['mas'],'legajos_menos':p['menos']}
                    for p in final_report['perfiles'] if p['id'] in ('perfil-2','perfil-6')]},
      'cache_grupal_calculado_at':cache['calculado_at'],'evaluaciones_periodo':total_eval,
      'recalculo_grupal':{'filas_nivel_2':len(group.get('nivel_2',[])),'filas_nivel_3':len(group.get('nivel_3',[]))},
      'recalculo_individual':individual}
    result_path=OUT_HTML.with_name(OUT_HTML.stem+'_recalculo.json')
    result_path.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False,indent=2))

if __name__=='__main__': asyncio.run(main())
