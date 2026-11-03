"""Cache and reconcile Clark production from Oracle PV_ETAPA_CAB."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv

load_dotenv(ROOT / '.env', override=True)
from routers.analisis_premio_productividad import _query_oracle

DB = ROOT / 'datos' / 'laboratorio_premios.db'
BACKUP_DB = ROOT / 'datos' / 'backups' / 'clark_produccion_pre_20261030.sqlite'
RUN_PREFIX = 'ETAPA_AGOSTO_2026_SIN_FILTRO_ID_R1_'
CLARK_NAMES = ('GUARDAD', 'SURTIDO P.C', 'UBICAC.REAPRO', 'EXTRAC.REAPRO', 'EXTRAC.TRASP')

CAB_QUERY = '''
SELECT TO_CHAR(D.FECHA) AS FECHA, D.ID AS ID_DIA_LABORAL,
       A.LEGAJO, A.ID AS ID_ETAPA, A.FYHINI, A.FYHFIN,
       A.COD_FUNCION, A.DESC_FUNCION, A.DIVISION, A.SECTOR,
       NVL(A.PRODUCCION_REAL,0) AS PRODUCCION_REAL
FROM PV_DIA_LABORAL D
JOIN PV_ETAPA_CAB A ON A.ID_PV_DIA_LABORAL=D.ID
WHERE D.FECHA=:fecha
  AND EXISTS (
      SELECT 1
      FROM PV_FUNCION F
      JOIN PV_GRUPO_DE_FUNCIONES_DET G ON G.ID_PV_FUNCION=F.ID
      JOIN PV_GRUPO_DE_FUNCIONES_CAB H ON H.ID=G.ID_PV_GRUPO_DE_FUNCIONES_CAB
      WHERE F.CODIGO=A.COD_FUNCION AND UPPER(TRIM(H.DESCRIPCION))='CLARK'
  )
ORDER BY A.ID'''


def _text(value: Any) -> str:
    return '' if value is None else str(value).strip()


def _norm(value: Any) -> str:
    text = _text(value).upper()
    if text.endswith('.0') and text[:-2].isdigit():
        return text[:-2]
    return text


def ensure_schema(db: sqlite3.Connection) -> None:
    columns = {row[1] for row in db.execute('PRAGMA table_info(lab_cache_agrupado)')}
    if 'produccion_real' not in columns:
        db.execute('ALTER TABLE lab_cache_agrupado ADD COLUMN produccion_real REAL')
    db.execute('''CREATE TABLE IF NOT EXISTS lab_cache_clark_cab_raw(
        run_id TEXT NOT NULL, fecha TEXT NOT NULL, id_dia_laboral TEXT NOT NULL DEFAULT '',
        legajo TEXT NOT NULL, id_etapa TEXT NOT NULL, cod_funcion TEXT NOT NULL DEFAULT '',
        desc_funcion TEXT NOT NULL DEFAULT '', division TEXT NOT NULL DEFAULT '',
        sector TEXT NOT NULL DEFAULT '', fyhini TEXT, fyhfin TEXT,
        produccion_real REAL NOT NULL DEFAULT 0, raw_json TEXT NOT NULL DEFAULT '',
        PRIMARY KEY(run_id,id_etapa))''')
    db.execute('CREATE INDEX IF NOT EXISTS idx_clark_cab_fecha_legajo ON lab_cache_clark_cab_raw(fecha,legajo)')
    db.execute('''CREATE TABLE IF NOT EXISTS lab_cache_clark_cab_estado(
        fecha TEXT PRIMARY KEY, run_id TEXT NOT NULL, estado TEXT NOT NULL,
        etapas INTEGER NOT NULL DEFAULT 0, grupos_cache INTEGER NOT NULL DEFAULT 0,
        produccion_real REAL NOT NULL DEFAULT 0, diferencias_grupos INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, detalle TEXT NOT NULL DEFAULT '')''')


def _key(row: dict[str, Any]) -> tuple[str, ...]:
    return tuple(_norm(row.get(k)) for k in ('fecha', 'legajo', 'desc_funcion', 'division', 'sector'))


def update_day(fecha: str, run_id: str | None = None, source: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Fetch one Oracle day, archive headers, update aggregate cache and reconcile."""
    fecha = datetime.strptime(str(fecha), '%Y%m%d').strftime('%Y%m%d')
    run_id = run_id or RUN_PREFIX + fecha
    source = _query_oracle(CAB_QUERY, {'fecha': int(fecha)}) if source is None else source
    oracle_groups: dict[tuple[str, ...], float] = {}
    stage_rows = []
    for row in source:
        rec = {str(k).lower(): v for k, v in row.items()}
        rec['fecha'] = fecha
        rec['produccion_real'] = float(rec.get('produccion_real') or 0)
        key = _key(rec)
        oracle_groups[key] = oracle_groups.get(key, 0.0) + rec['produccion_real']
        raw_json = json.dumps(row, ensure_ascii=False, sort_keys=True, default=str)
        stage_rows.append((run_id, fecha, _text(rec.get('id_dia_laboral')),
            _text(rec.get('legajo')), _text(rec.get('id_etapa')),
            _text(rec.get('cod_funcion')), _text(rec.get('desc_funcion')),
            _text(rec.get('division')), _text(rec.get('sector')),
            _text(rec.get('fyhini')), _text(rec.get('fyhfin')),
            rec['produccion_real'], raw_json))
    if len({row[4] for row in stage_rows}) != len(stage_rows):
        raise RuntimeError(f'{fecha}: Oracle devolvió ID_ETAPA duplicados; no se modifica el cache.')

    with sqlite3.connect(DB, timeout=120) as db:
        db.execute('PRAGMA busy_timeout=120000')
        ensure_schema(db)
        local_rows = db.execute('''SELECT rowid,fecha,legajo,desc_funcion,division,sector
            FROM lab_cache_agrupado
            WHERE fecha=? AND UPPER(TRIM(COALESCE(desc_funcion,''))) IN (?,?,?,?,?)''',
            (fecha, *CLARK_NAMES)).fetchall()
        local_by_key: dict[tuple[str, ...], list[int]] = {}
        for rowid, f, l, desc, div, sec in local_rows:
            key = _key({'fecha': f, 'legajo': l, 'desc_funcion': desc, 'division': div, 'sector': sec})
            local_by_key.setdefault(key, []).append(rowid)
        missing_local = sorted(set(oracle_groups) - set(local_by_key))
        duplicates = {key: ids for key, ids in local_by_key.items() if len(ids) != 1}
        if missing_local or duplicates:
            raise RuntimeError(f'{fecha}: conciliación cancelada; cabeceras sin grupo local={len(missing_local)}, '
                               f'grupos locales duplicados={len(duplicates)}; cache sin modificar.')

        # A local description can exist for a code outside the Clark group.
        # It stays visible as an audit key, with zero Clark contribution.
        updates = [(oracle_groups.get(key, 0.0), ids[0]) for key, ids in local_by_key.items()]
        total_oracle = sum(float(row[11]) for row in stage_rows)
        with db:
            db.execute('DELETE FROM lab_cache_clark_cab_raw WHERE run_id=? AND fecha=?', (run_id, fecha))
            db.executemany('''INSERT INTO lab_cache_clark_cab_raw
                (run_id,fecha,id_dia_laboral,legajo,id_etapa,cod_funcion,desc_funcion,division,sector,
                 fyhini,fyhfin,produccion_real,raw_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''', stage_rows)
            db.executemany('UPDATE lab_cache_agrupado SET produccion_real=? WHERE rowid=?', updates)
            db.execute('''INSERT INTO lab_cache_clark_cab_estado
                (fecha,run_id,estado,etapas,grupos_cache,produccion_real,diferencias_grupos,detalle)
                VALUES(?,?,'OK',?,?,?,?,?) ON CONFLICT(fecha) DO UPDATE SET
                run_id=excluded.run_id,estado='OK',etapas=excluded.etapas,
                grupos_cache=excluded.grupos_cache,produccion_real=excluded.produccion_real,
                diferencias_grupos=excluded.diferencias_grupos,
                updated_at=CURRENT_TIMESTAMP,detalle=excluded.detalle''',
                (fecha, run_id, len(stage_rows), len(local_rows), total_oracle,
                 len(set(local_by_key) - set(oracle_groups)),
                 'Cabeceras PV_ETAPA_CAB agrupadas por fecha/legajo/función/división/sector.'))
            cache_total = db.execute('''SELECT COALESCE(SUM(produccion_real),0)
                FROM lab_cache_agrupado WHERE fecha=? AND UPPER(TRIM(COALESCE(desc_funcion,''))) IN (?,?,?,?,?)''',
                (fecha, *CLARK_NAMES)).fetchone()[0]
            if abs(float(cache_total or 0) - total_oracle) > 0.000001:
                raise RuntimeError(f'{fecha}: control de total falló Oracle={total_oracle} cache={cache_total}.')
    return {'fecha': fecha, 'etapas': len(stage_rows), 'grupos_cache': len(local_rows),
            'produccion_real': total_oracle, 'produccion_cache': float(cache_total or 0),
            'claves_locales_sin_cabecera': len(set(local_by_key) - set(oracle_groups)), 'estado': 'OK'}


def reclassify_duration_cache(desde: str, hasta: str) -> None:
    """Move EXTRAC.TRASP elapsed-time rows into Clark after correcting its alias."""
    with sqlite3.connect(DB, timeout=120) as db:
        db.execute('PRAGMA busy_timeout=120000')
        with db:
            db.execute('''INSERT INTO lab_actividad_duracion_cache
                (fecha,legajo,operacion,division,segundos_validos,etapas_tiempo,etapas_inconsistentes,updated_at)
                SELECT fecha,legajo,'CLARK',division,segundos_validos,etapas_tiempo,etapas_inconsistentes,
                       CURRENT_TIMESTAMP
                FROM lab_actividad_duracion_cache
                WHERE fecha>=? AND fecha<=? AND UPPER(TRIM(operacion))='EXTRAC.TRASP'
                ON CONFLICT(fecha,legajo,operacion,division) DO UPDATE SET
                    segundos_validos=lab_actividad_duracion_cache.segundos_validos+excluded.segundos_validos,
                    etapas_tiempo=lab_actividad_duracion_cache.etapas_tiempo+excluded.etapas_tiempo,
                    etapas_inconsistentes=lab_actividad_duracion_cache.etapas_inconsistentes+excluded.etapas_inconsistentes,
                    updated_at=CURRENT_TIMESTAMP''', (desde, hasta))
            db.execute('''DELETE FROM lab_actividad_duracion_cache
                WHERE fecha>=? AND fecha<=? AND UPPER(TRIM(operacion))='EXTRAC.TRASP' ''', (desde, hasta))


def backup_detail_day(fecha: str) -> None:
    """Preserve the exact pre-refresh detail and aggregate rows for one day."""
    suffix = datetime.strptime(fecha, '%Y%m%d').strftime('%Y%m%d')
    run_id = RUN_PREFIX + suffix
    with sqlite3.connect(DB, timeout=120) as db:
        db.execute('PRAGMA busy_timeout=120000')
        db.execute('ATTACH DATABASE ? AS prior', (str(BACKUP_DB),))
        existing = {r[0] for r in db.execute("SELECT name FROM prior.sqlite_master WHERE type='table'")}
        with db:
            for name, sql in {
                f'etapa_detalle_raw_{suffix}': f"SELECT * FROM main.lab_etapa_detalle_raw WHERE fecha='{suffix}' AND run_id='{run_id}'",
                f'cache_agrupado_{suffix}': f"SELECT * FROM main.lab_cache_agrupado WHERE fecha='{suffix}'",
                f'cache_wms_batch_{suffix}': f"SELECT * FROM main.lab_cache_wms_batch WHERE fecha='{suffix}'",
            }.items():
                if name not in existing:
                    db.execute(f'CREATE TABLE prior.{name} AS {sql}')
            db.execute('''CREATE TABLE IF NOT EXISTS prior.daily_backup_manifest(
                fecha TEXT PRIMARY KEY, run_id TEXT NOT NULL, saved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                raw_rows INTEGER NOT NULL DEFAULT 0, aggregate_rows INTEGER NOT NULL DEFAULT 0)''')
            raw_rows = db.execute(f'SELECT COUNT(*) FROM prior.etapa_detalle_raw_{suffix}').fetchone()[0]
            aggregate_rows = db.execute(f'SELECT COUNT(*) FROM prior.cache_agrupado_{suffix}').fetchone()[0]
            db.execute('''INSERT OR IGNORE INTO prior.daily_backup_manifest(fecha,run_id,raw_rows,aggregate_rows)
                VALUES(?,?,?,?)''', (suffix, run_id, raw_rows, aggregate_rows))
        print(f'{suffix} BACKUP_PRE_REFRESH raw={raw_rows} agrupados={aggregate_rows} '
              f"backup_bytes={os.path.getsize(BACKUP_DB)}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--desde', required=True)
    parser.add_argument('--hasta', required=True)
    parser.add_argument('--forzar', action='store_true')
    parser.add_argument('--solo-cabeceras', action='store_true',
                        help='Concilia la duración de Clark sin volver a consultar Oracle.')
    parser.add_argument('--reparar-detalle', action='store_true',
                        help='Si faltan grupos de cabecera, respalda y reimporta desde Oracle solo ese día.')
    args = parser.parse_args()
    start = datetime.strptime(args.desde, '%Y-%m-%d').date()
    end = datetime.strptime(args.hasta, '%Y-%m-%d').date()
    if end < start:
        raise SystemExit('--hasta no puede ser anterior a --desde.')
    if args.solo_cabeceras:
        reclassify_duration_cache(start.strftime('%Y%m%d'), end.strftime('%Y%m%d'))
        print('Clasificación de tiempos Clark actualizada.', flush=True)
        return
    day = start
    while day <= end:
        fecha = day.strftime('%Y%m%d')
        run_id = RUN_PREFIX + fecha
        if not args.forzar:
            with sqlite3.connect(DB, timeout=120) as db:
                ensure_schema(db)
                state = db.execute('SELECT estado,run_id FROM lab_cache_clark_cab_estado WHERE fecha=?', (fecha,)).fetchone()
            if state and state == ('OK', run_id):
                print(fecha, 'YA_CONCILIADO', flush=True)
                day += timedelta(days=1)
                continue
        print(fecha, 'CONSULTANDO_CABECERAS', flush=True)
        try:
            result = update_day(fecha, run_id)
        except RuntimeError as exc:
            if not args.reparar_detalle or 'cabeceras sin grupo local' not in str(exc):
                raise
            backup_detail_day(fecha)
            command = [sys.executable, str(ROOT / 'scripts' / 'cache_wms_estudio_batch.py'),
                       '--desde', day.isoformat(), '--hasta', day.isoformat(), '--forzar']
            print(fecha, 'REIMPORTANDO_DETALLE_COMPLETO_DEL_DIA', flush=True)
            subprocess.run(command, cwd=ROOT, check=True)
            with sqlite3.connect(DB, timeout=120) as db:
                state = db.execute('SELECT estado,run_id FROM lab_cache_clark_cab_estado WHERE fecha=?', (fecha,)).fetchone()
            if state != ('OK', run_id):
                raise RuntimeError(f'{fecha}: la reimportación no dejó una conciliación de cabecera OK.') from exc
            day += timedelta(days=1)
            continue
        print(fecha, f"OK etapas={result['etapas']} grupos={result['grupos_cache']} "
              f"PRODUCCION_REAL={result['produccion_real']:,.3f} etiquetas_locales_sin_cabecera="
              f"{result['claves_locales_sin_cabecera']}", flush=True)
        day += timedelta(days=1)
    reclassify_duration_cache(start.strftime('%Y%m%d'), end.strftime('%Y%m%d'))


if __name__ == '__main__':
    main()
