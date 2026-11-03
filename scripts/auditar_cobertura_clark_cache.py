"""Read-only coverage audit of Clark PV_ETAPA_CAB IDs versus local WMS detail."""
from __future__ import annotations

import sqlite3
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv
load_dotenv(ROOT / '.env', override=True)
from routers.analisis_premio_productividad import _query_oracle
from scripts.cache_clark_produccion import DB, RUN_PREFIX


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--desde', required=True)
    parser.add_argument('--hasta', required=True)
    args = parser.parse_args()
    desde = datetime.strptime(args.desde, '%Y-%m-%d').strftime('%Y%m%d')
    hasta = datetime.strptime(args.hasta, '%Y-%m-%d').strftime('%Y%m%d')
    query = '''
    SELECT TO_CHAR(D.FECHA) FECHA,A.ID ID_ETAPA
    FROM PV_DIA_LABORAL D JOIN PV_ETAPA_CAB A ON A.ID_PV_DIA_LABORAL=D.ID
    WHERE D.FECHA BETWEEN :desde AND :hasta
      AND EXISTS (SELECT 1 FROM PV_FUNCION F
          JOIN PV_GRUPO_DE_FUNCIONES_DET G ON G.ID_PV_FUNCION=F.ID
          JOIN PV_GRUPO_DE_FUNCIONES_CAB H ON H.ID=G.ID_PV_GRUPO_DE_FUNCIONES_CAB
          WHERE F.CODIGO=A.COD_FUNCION AND UPPER(TRIM(H.DESCRIPCION))='CLARK')
    '''
    oracle = _query_oracle(query, {'desde': int(desde), 'hasta': int(hasta)})
    src: dict[str, set[str]] = defaultdict(set)
    for row in oracle:
        fecha = str(row.get('FECHA') or '').replace('-', '')[:8]
        etapa = str(row.get('ID_ETAPA') or '').strip()
        if fecha and etapa:
            src[fecha].add(etapa)
    with sqlite3.connect(DB, timeout=120) as db:
        local: dict[str, set[str]] = defaultdict(set)
        q = '''SELECT fecha,id_etapa FROM lab_etapa_detalle_raw
               WHERE fecha>=? AND fecha<=? AND run_id LIKE ?
                 AND UPPER(TRIM(COALESCE(desc_funcion,''))) IN
                     ('GUARDAD','SURTIDO P.C','UBICAC.REAPRO','EXTRAC.REAPRO','EXTRAC.TRASP')'''
        for fecha, etapa in db.execute(q, (desde, hasta, RUN_PREFIX + '%')):
            if fecha and etapa:
                local[str(fecha)].add(str(etapa).strip())
        batches = dict(db.execute('SELECT fecha,estado FROM lab_cache_wms_batch WHERE fecha>=? AND fecha<=?', (desde, hasta)))
    print(f"date,oracle_stage_ids,local_stage_ids,missing_ids,batch_state")
    for fecha in sorted(set(src) | set(local)):
        missing = src.get(fecha, set()) - local.get(fecha, set())
        print(f"{fecha},{len(src.get(fecha,set()))},{len(local.get(fecha,set()))},{len(missing)},{batches.get(fecha,'')}")
    print(f"TOTAL,{sum(len(x) for x in src.values())},{sum(len(x) for x in local.values())},"
          f"{sum(len(src.get(f,set())-local.get(f,set())) for f in src)},")


if __name__ == '__main__':
    main()
