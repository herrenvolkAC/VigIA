import sys,json
from pathlib import Path
sys.path.insert(0,str(Path.cwd()))
from dotenv import load_dotenv
load_dotenv(override=True)
from routers.analisis_premio_productividad import _query_oracle
out=Path('outputs/informe_legajos_pv_marzo_complemento');out.mkdir(exist_ok=True)
b={'desde':20260320,'hasta':20260331,'legajos':[86039,89963,103999,109203,121583]}
queries={
'dias':'''SELECT A.* FROM PV_DIA_LABORAL A WHERE A.FECHA BETWEEN :desde AND :hasta AND A.LEGAJO IN (:legajos) ORDER BY A.FECHA,A.LEGAJO''',
'detalle':'''SELECT A.FECHA,A.LEGAJO,B.*,G.DESCRIPCION OPERACION FROM PV_DIA_LABORAL A JOIN PV_LIQUIDAC_DIA_DET1 B ON B.ID_PV_DIA_LABORAL=A.ID LEFT JOIN PV_GRUPO_DE_FUNCIONES_CAB G ON G.ID=B.ID_PV_GRUPO_DE_FUNCIONES WHERE A.FECHA BETWEEN :desde AND :hasta AND A.LEGAJO IN (:legajos) ORDER BY A.FECHA,A.LEGAJO,B.ID''',
'produccion':'''SELECT A.FECHA,A.LEGAJO,B.* FROM PV_DIA_LABORAL A JOIN PV_LIQUIDAC_DIA_DET2 B ON B.ID_PV_DIA_LABORAL=A.ID WHERE A.FECHA BETWEEN :desde AND :hasta AND A.LEGAJO IN (:legajos)'''
}
for k,q in queries.items():
 print('Consultando',k,flush=True)
 rows=_query_oracle(q,b)
 (out/(k+'.json')).write_text(json.dumps(rows,ensure_ascii=False,default=str),encoding='utf8')
 print(k,len(rows),'columnas',list(rows[0]) if rows else [],flush=True)
(out/'consultas.json').write_text(json.dumps(queries,ensure_ascii=False,indent=2),encoding='utf8')
