"""Consulta agregada de produccion directamente en Oracle."""
from __future__ import annotations

import asyncio
import logging
from calendar import monthrange
from datetime import datetime, timedelta
from time import perf_counter, monotonic

from fastapi import HTTPException

from routers.productividad_analisis import _query_productive_db_sql

logger = logging.getLogger("vigia.rendimiento_produccion_oracle")
CACHE_SECONDS = 300
QUERY_TIMEOUT_SECONDS = 90
_cache: dict[tuple[str, str, str], tuple[float, dict]] = {}
_query_lock = asyncio.Lock()


def validate_range(fecha_desde: str, fecha_hasta: str) -> tuple[datetime, datetime]:
    try:
        start = datetime.strptime(fecha_desde, "%Y-%m-%d")
        end = datetime.strptime(fecha_hasta, "%Y-%m-%d")
        if start.strftime("%Y-%m-%d") != fecha_desde or end.strftime("%Y-%m-%d") != fecha_hasta:
            raise ValueError()
        month = start.month % 12 + 1
        year = start.year + (start.month == 12)
        limit = start.replace(year=year, month=month, day=min(start.day, monthrange(year, month)[1])) - timedelta(days=1)
    except ValueError as exc:
        raise HTTPException(400, "Selecciona fechas validas (AAAA-MM-DD).") from exc
    if end < start:
        raise HTTPException(400, "La fecha de fin debe ser igual o posterior al inicio.")
    if end > limit:
        raise HTTPException(400, "La consulta directa a Oracle admite como maximo un mes desde la fecha de inicio.")
    return start, end


def production_sql(operacion: str) -> str:
    # No se filtran tiempos: una etapa sin duracion puede registrar produccion.
    # RF-09 es solo surtido de pallets completos, no el total de funciones Clark.
    if operacion == "CLARK_SPC":
        operation_filter = "A.COD_FUNCION = 'RF-09'"
    elif operacion == "PICKING":
        operation_filter = """EXISTS (
            SELECT 1 FROM PV_FUNCION F
            JOIN PV_GRUPO_DE_FUNCIONES_DET GD ON GD.ID_PV_FUNCION = F.ID
            JOIN PV_GRUPO_DE_FUNCIONES_CAB GC ON GC.ID = GD.ID_PV_GRUPO_DE_FUNCIONES_CAB
            WHERE F.CODIGO = A.COD_FUNCION
              AND (UPPER(TRIM(GC.DESCRIPCION)) = 'PICKING' OR GC.ID = 1)
        )"""
    else:
        raise HTTPException(400, "Operacion de produccion no disponible.")
    branches = []
    for priority, table in enumerate(("PV_ETAPA_CAB", "PV_ETAPA_CAB_HIST")):
        index = "ID_PV_DIA_LABORAL_IND" if priority == 0 else "ID_PV_ETAPA_CAB_HIST_01"
        # Oracle conserva algunas etapas en ambos origenes. Se prefiere CAB,
        # usando su indice por ID, sin ordenar todo el detalle del mes.
        historic_filter = "" if priority == 0 else """AND NOT EXISTS (
            SELECT 1 FROM PV_ETAPA_CAB LIVE
            WHERE LIVE.ID = A.ID AND LIVE.ID_PV_DIA_LABORAL = A.ID_PV_DIA_LABORAL
        )"""
        branches.append(f"""
            SELECT /*+ LEADING(D A) USE_NL(A) INDEX(A {index}) */
                   D.FECHA, A.DIVISION, TRIM(A.SECTOR) SECTOR,
                   SUM(NVL(A.PRODUCCION_REAL, 0)) CANTIDAD, COUNT(*) ETAPAS
            FROM DIAS D JOIN {table} A ON A.ID_PV_DIA_LABORAL = D.ID
            WHERE {operation_filter} {historic_filter}
            GROUP BY D.FECHA, A.DIVISION, TRIM(A.SECTOR)
        """)
    return """
        WITH DIAS AS (
            SELECT /*+ MATERIALIZE */ ID, FECHA FROM PV_DIA_LABORAL
            WHERE FECHA BETWEEN TO_NUMBER(TO_CHAR(TO_DATE(:fecha_desde, 'YYYY-MM-DD'), 'YYYYMMDD'))
                            AND TO_NUMBER(TO_CHAR(TO_DATE(:fecha_hasta, 'YYYY-MM-DD'), 'YYYYMMDD'))
        ), ETAPAS AS (
    """ + " UNION ALL ".join(branches) + """
        )
        SELECT FECHA, DIVISION AS DIVISION_ID, TRIM(SECTOR) SECTOR,
               SUM(CANTIDAD) CANTIDAD, SUM(ETAPAS) ETAPAS
        FROM ETAPAS
        GROUP BY FECHA, DIVISION, TRIM(SECTOR)
        ORDER BY FECHA, DIVISION, TRIM(SECTOR)
    """


async def query_production(fecha_desde: str, fecha_hasta: str, operacion: str) -> dict:
    start, end = validate_range(fecha_desde, fecha_hasta)
    sql = production_sql(operacion)
    key = (fecha_desde, fecha_hasta, operacion)
    cached = _cache.get(key)
    if cached and monotonic() - cached[0] < CACHE_SECONDS:
        return {**cached[1], "cache_hit": True}
    if _query_lock.locked():
        raise HTTPException(429, "Hay una consulta de produccion en curso. Espera a que termine y vuelve a consultar.")
    async with _query_lock:
        started = perf_counter()
        try:
            rows = await asyncio.to_thread(
                _query_productive_db_sql, sql, fecha_desde=fecha_desde,
                fecha_hasta=fecha_hasta, raw_sql=True, timeout_seconds=QUERY_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            logger.warning("Oracle produccion fallo (%s): %.2fs", type(exc).__name__, perf_counter() - started)
            raise HTTPException(503, "Oracle no pudo completar la consulta. Reduce el rango o reintenta mas tarde.") from exc
        elapsed = round(perf_counter() - started, 3)
        days = [(start + timedelta(days=i)).date().isoformat() for i in range((end - start).days + 1)]
        result = {
            "source": "oracle_direct", "operacion": operacion,
            "fecha_desde": fecha_desde, "fecha_hasta": fecha_hasta,
            "rows": rows, "dias_consultados": days, "query_seconds": elapsed,
            "consultado_en": datetime.now().isoformat(timespec="seconds"),
            "cache_hit": False, "cache_seconds": CACHE_SECONDS,
            "unidad": "bultos" if operacion == "PICKING" else "unidades registradas",
        }
        if len(_cache) >= 24:
            _cache.pop(next(iter(_cache)))
        _cache[key] = (monotonic(), result)
        logger.info("Oracle produccion %s %s..%s: %.3fs, %d filas", operacion, fecha_desde, fecha_hasta, elapsed, len(rows))
        return result
