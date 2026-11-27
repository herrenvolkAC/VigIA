"""
VigIA v2.0 · Analisis de productividad desde BD productiva.

Consulta movimientos de Picking bajo demanda y genera:
- resumen interno agregado por operario
- productividad por zona
- comparativas historicas sobre vigia.db
- lectura IA cacheada sobre el resumen agregado
"""
import asyncio
import base64
import hashlib
import io
import json
import logging
import math
import os
import subprocess
import statistics
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from db.schema import DB_PATH
from routers.ai import _call_ai, _extract_json

logger = logging.getLogger("vigia.productividad_analisis")
router = APIRouter(prefix="/api/productividad", tags=["productividad-analisis"])
BASE_DIR = Path(__file__).parent.parent
JAVA_HELPER_SRC = BASE_DIR / "scripts" / "OracleProductividadQuery.java"
JAVA_BUILD_DIR = BASE_DIR / "scripts" / "java_build"
AI_PROMPT_VERSION = "productividad-v2"
DEFAULT_PRODUCTIVIDAD_ONLINE_OPERACIONES = [
    "PICKING",
    "GUARADO PALETS ENTRADA",
    "EXTRACCION TRASPASOS",
    "AJUSTE EN HCO. DE PICKING (X)",
    "AJUSTE EN HCO. DE PICKING (-)",
    "AJUSTE EN HCO. DE PICKING (+)",
    "AJUSTE INV. -",
    "AJUSTE INV. +",
]

QUERY_PRODUCTIVIDAD = """
SELECT
    FCREAREG AS FHMovimiento,
    CTIPTRAB AS TipoTrabajo,
    CNUPALET AS NroPallet,
    QCANTIDA AS Cantidad,
    CREFEREN AS Referencia,
    CZONAORI AS ZonaOrigen,
    CUBIORIG AS UbicOrige,
    COPECREA AS Operario,
    QPESOREG AS PesoRegistrado
FROM F132HIST
WHERE FCREAREG >= TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS')
  AND FCREAREG <= TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS')
  AND CDESCRIP = 'Picking'
ORDER BY FCREAREG
"""

QUERY_HISTORIA_PRODUCTIVIDAD_LEGAJO = """
SELECT
    A.FECHA,
    C.DESCRIPCION AS FUNCION,
    B.PROD_REAL,
    B.PROD_EQUIVAL_POR_SECTOR
FROM PV_DIA_LABORAL A
JOIN PV_LIQUIDAC_DIA_DET2 B ON A.ID = B.ID_PV_DIA_LABORAL
JOIN PV_GRUPO_DE_FUNCIONES_CAB C ON C.ID = B.ID_PV_GRUPO_DE_FUNCIONES
WHERE A.FECHA >= :fecha_desde
  AND A.FECHA <= :fecha_hasta
  AND A.LEGAJO = :legajo
  AND (B.PROD_REAL > 0 OR B.PROD_EQUIVAL_POR_SECTOR > 0)
ORDER BY A.FECHA, C.DESCRIPCION
"""

QUERY_HISTORIA_PRODUCTIVIDAD_BULK = """
SELECT
    A.FECHA,
    A.LEGAJO,
    SUM(B.PROD_REAL) AS PRODUCCION,
    SUM(B.TIEMPO_DURANTE_PH_EN_SEGUNDOS) AS TIEMPONETO,
    SUM(B.TIEMPO_TOTAL_EN_SEGUNDOS) AS TIEMPOTOTAL,
    C.DESCRIPCION AS FUNCION,
    C.ID_DE_UNIDAD_DE_PRODUCCION AS TIPO
FROM PV_DIA_LABORAL A
JOIN PV_LIQUIDAC_DIA_DET2 B
  ON A.ID = B.ID_PV_DIA_LABORAL
JOIN PV_GRUPO_DE_FUNCIONES_CAB C
  ON B.ID_PV_GRUPO_DE_FUNCIONES = C.ID
WHERE A.FECHA >= :fecha_desde
  AND A.FECHA <= :fecha_hasta
GROUP BY A.FECHA, A.LEGAJO, C.DESCRIPCION, C.ID_DE_UNIDAD_DE_PRODUCCION
ORDER BY A.FECHA, A.LEGAJO, C.DESCRIPCION
"""

QUERY_HISTORIA_TNC_LEGAJO = """
SELECT
    A.FECHA,
    B.DESCRIP_DE_FUNCION,
    B.CANTIDAD_DE_CORTES_HECHOS,
    B.TIEMPO_EXCEDIDO_EN_SEGUNDOS
FROM PV_DIA_LABORAL A
JOIN PV_LIQUIDAC_DIA_DET3 B ON A.ID = B.ID_PV_DIA_LABORAL
WHERE A.LEGAJO = :legajo
  AND A.FECHA >= :fecha_desde
  AND A.FECHA <= :fecha_hasta
  AND B.TIEMPO_EXCEDIDO_EN_SEGUNDOS > 0
ORDER BY A.FECHA, B.DESCRIP_DE_FUNCION
"""

QUERY_HISTORIA_ACTIVIDAD_OPERACIONES = """
SELECT
    TO_CHAR(FCREAREG, 'YYYY-MM-DD') AS FECHA,
    CDESCRIP AS OPERACION
FROM (
    SELECT DISTINCT TRUNC(FCREAREG) AS FCREAREG, CDESCRIP
    FROM F132HIST
    WHERE COPECREA = :legajo
      AND FCREAREG >= TO_DATE(:fecha_desde, 'YYYY-MM-DD')
      AND FCREAREG < TO_DATE(:fecha_hasta, 'YYYY-MM-DD') + 1
      AND CDESCRIP NOT IN ('ENTREGA DE EQUIPO', 'DEVOLUCION DE EQUIPO')
    UNION
    SELECT DISTINCT TRUNC(FCREAREG) AS FCREAREG, CDESCRIP
    FROM F132HIST_HIST
    WHERE COPECREA = :legajo
      AND FCREAREG >= TO_DATE(:fecha_desde, 'YYYY-MM-DD')
      AND FCREAREG < TO_DATE(:fecha_hasta, 'YYYY-MM-DD') + 1
      AND CDESCRIP NOT IN ('ENTREGA DE EQUIPO', 'DEVOLUCION DE EQUIPO')
)
ORDER BY FECHA, OPERACION
"""

QUERY_HISTORIA_ACTIVIDAD_OPERACIONES_BULK = """
SELECT
    COPECREA AS LEGAJO,
    TO_CHAR(FCREAREG, 'YYYY-MM-DD') AS FECHA,
    CDESCRIP AS OPERACION
FROM (
    SELECT DISTINCT COPECREA, TRUNC(FCREAREG) AS FCREAREG, CDESCRIP
    FROM F132HIST
    WHERE FCREAREG >= TO_DATE(:fecha_desde, 'YYYY-MM-DD')
      AND FCREAREG < TO_DATE(:fecha_hasta, 'YYYY-MM-DD') + 1
      AND CDESCRIP NOT IN ('ENTREGA DE EQUIPO', 'DEVOLUCION DE EQUIPO')
      AND COPECREA IS NOT NULL
    UNION
    SELECT DISTINCT COPECREA, TRUNC(FCREAREG) AS FCREAREG, CDESCRIP
    FROM F132HIST_HIST
    WHERE FCREAREG >= TO_DATE(:fecha_desde, 'YYYY-MM-DD')
      AND FCREAREG < TO_DATE(:fecha_hasta, 'YYYY-MM-DD') + 1
      AND CDESCRIP NOT IN ('ENTREGA DE EQUIPO', 'DEVOLUCION DE EQUIPO')
      AND COPECREA IS NOT NULL
)
ORDER BY FECHA, LEGAJO, OPERACION
"""

QUERY_PLANTEL_LEGAJO_ACTIVIDADES = """
SELECT DISTINCT
    TO_CHAR(TRUNC(A.FCREAREG - 14/24), 'YYYY-MM-DD') AS FECHA,
    A.COPECREA AS LEGAJO,
    CASE WHEN UPPER(TRIM(A.CDESCRIP)) IN ('EXTRACCION DE REAPROS', 'EXTRACCION TRASPASOS', 'GUARADO PALETS ENTRADA', 'PNC SURTIDO P.COMPLETOS', 'PNC EXTRACCION DE REAPROS', 'SURTIDO P.COMPLETOS', 'UBICACION DE REAPROS', 'UBICACION TRASPASOS') THEN 'CLARK' WHEN UPPER(TRIM(A.CDESCRIP)) IN ('FIN DESCARGA PALLETS RECEP', 'INICIO DESCARGA PALLETS RECEP', 'REVISION PALETS ENTRADA') THEN 'RECEPCION' WHEN UPPER(TRIM(A.CDESCRIP)) IN ('ALTA CONSOLIDACION CARGA', 'ALTA CONSOLIDACION RF-68', 'CAMBIO PALET ANDEN', 'CIERRE EXPEDICION', 'CONTROL DE CARGA', 'INICIO TRASLADO RF-59', 'MODI CONSOLIDACION CARGA', 'TRASLADO A SALA DE ESPERA', 'TRASLADO RF-59') THEN 'CARGA' ELSE TRIM(A.CDESCRIP) END AS ACTIVIDAD
FROM F132HIST A
WHERE A.FCREAREG >= TO_DATE(:fecha_desde, 'YYYY-MM-DD') + 14/24
  AND A.FCREAREG < TO_DATE(:fecha_hasta, 'YYYY-MM-DD') + 1 + 14/24
  AND A.COPECREA IS NOT NULL
  AND TRIM(A.CDESCRIP) IS NOT NULL
  AND UPPER(TRIM(A.CDESCRIP)) NOT IN ('ALTA CONSOLIDACION RF-67', 'ALTA CONSOLIDACION RF-93', 'BAJA CONSOLIDACION', 'ENTREGA DE EQUIPO', 'SUPERVISION PALLET RACK', 'TRANSPORTE DE PALETS', 'DEVOLUCION DE EQUIPO', 'ZUNCHADO PALLET', 'VERIFICACION PICKING', 'TRASPASO DE EQUIPO', 'SALIDA ROTOS', 'REVISION CROSS DOCK', 'MODI CONSOLIDACION RF-93')
UNION
SELECT DISTINCT
    TO_CHAR(TRUNC(A.FCREAREG - 14/24), 'YYYY-MM-DD') AS FECHA,
    A.COPECREA AS LEGAJO,
    CASE WHEN UPPER(TRIM(A.CDESCRIP)) IN ('EXTRACCION DE REAPROS', 'EXTRACCION TRASPASOS', 'GUARADO PALETS ENTRADA', 'PNC SURTIDO P.COMPLETOS', 'PNC EXTRACCION DE REAPROS', 'SURTIDO P.COMPLETOS', 'UBICACION DE REAPROS', 'UBICACION TRASPASOS') THEN 'CLARK' WHEN UPPER(TRIM(A.CDESCRIP)) IN ('FIN DESCARGA PALLETS RECEP', 'INICIO DESCARGA PALLETS RECEP', 'REVISION PALETS ENTRADA') THEN 'RECEPCION' WHEN UPPER(TRIM(A.CDESCRIP)) IN ('ALTA CONSOLIDACION CARGA', 'ALTA CONSOLIDACION RF-68', 'CAMBIO PALET ANDEN', 'CIERRE EXPEDICION', 'CONTROL DE CARGA', 'INICIO TRASLADO RF-59', 'MODI CONSOLIDACION CARGA', 'TRASLADO A SALA DE ESPERA', 'TRASLADO RF-59') THEN 'CARGA' ELSE TRIM(A.CDESCRIP) END AS ACTIVIDAD
FROM F132HIST_HIST A
WHERE A.FCREAREG >= TO_DATE(:fecha_desde, 'YYYY-MM-DD') + 14/24
  AND A.FCREAREG < TO_DATE(:fecha_hasta, 'YYYY-MM-DD') + 1 + 14/24
  AND A.COPECREA IS NOT NULL
  AND TRIM(A.CDESCRIP) IS NOT NULL
  AND UPPER(TRIM(A.CDESCRIP)) NOT IN ('ALTA CONSOLIDACION RF-67', 'ALTA CONSOLIDACION RF-93', 'BAJA CONSOLIDACION', 'ENTREGA DE EQUIPO', 'SUPERVISION PALLET RACK', 'TRANSPORTE DE PALETS', 'DEVOLUCION DE EQUIPO', 'ZUNCHADO PALLET', 'VERIFICACION PICKING', 'TRASPASO DE EQUIPO', 'SALIDA ROTOS', 'REVISION CROSS DOCK', 'MODI CONSOLIDACION RF-93')
ORDER BY FECHA, LEGAJO, ACTIVIDAD
"""

QUERY_PLANTEL_OPERATIVO = """
SELECT
    A.FCREAREG AS FHMovimiento,
    A.COPECREA AS Operario,
    A.QCANTIDA AS Cantidad,
    A.CZONAORI AS ZonaOrigen,
    A.CNUPALET AS NroPallet,
    A.QPESOREG AS PesoRegistrado,
    SUB1.DESCDIVI AS Almacen
FROM F132HIST A
JOIN (
    SELECT DISTINCT CZONALMA, DESCDIVI
    FROM VW_UBICACIONES_DIVISION
    WHERE DESCDIVI IN ('SECTOR SECOS', 'VARIOS NO ALIMENTOS')
) SUB1
  ON SUB1.CZONALMA = A.CZONAORI
WHERE A.FCREAREG >= TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS')
  AND A.FCREAREG <= TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS')
  AND A.CDESCRIP = 'Picking'
ORDER BY A.FCREAREG
"""

QUERY_PRODUCTIVIDAD_ONLINE = """
WITH base AS (
    SELECT
        A.FCREAREG,
        A.CDESCRIP,
        A.CNUPALET,
        A.QCANTIDA,
        A.QPESOREG,
        A.COPECREA,
        B.NOMBRE AS OPERARIO,
        SUB1.DESCDIVI AS ALMACEN
    FROM F132HIST A
    LEFT JOIN PV_LEGAJO B
      ON A.COPECREA = B.LEGAJO
    LEFT JOIN (
        SELECT DISTINCT CZONALMA, DESCDIVI
        FROM VW_UBICACIONES_DIVISION
    ) SUB1
      ON SUB1.CZONALMA = A.CZONAORI
    WHERE A.FCREAREG >= TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS')
      AND A.FCREAREG <= TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS')
),
seq AS (
    SELECT
        b.*,
        LAG(b.FCREAREG) OVER (
            PARTITION BY b.COPECREA, b.CDESCRIP
            ORDER BY b.FCREAREG
        ) AS f_prev
    FROM base b
),
calc AS (
    SELECT
        NVL(ALMACEN, 'SIN MAPEAR') AS ALMACEN,
        COPECREA,
        OPERARIO,
        CDESCRIP,
        QCANTIDA,
        QPESOREG,
        CNUPALET,
        FCREAREG,
        CASE
            WHEN f_prev IS NULL THEN 0
            ELSE (FCREAREG - f_prev) * 86400
        END AS dur_s
    FROM seq
),
agg AS (
    SELECT
        ALMACEN,
        COPECREA,
        OPERARIO,
        UPPER(CDESCRIP) AS CDESCRIP,
        MIN(FCREAREG) AS PRIMER_MOV,
        MAX(FCREAREG) AS ULTIMO_MOV,
        ROUND((MAX(FCREAREG) - MIN(FCREAREG)) * 24 * 60, 1) AS MINUTOS_ACTIVOS,
        COUNT(*) AS LINEAS,
        SUM(QCANTIDA) AS CANTIDAD_TOTAL,
        SUM(QPESOREG) AS PESO_TOTAL,
        COUNT(DISTINCT CNUPALET) AS PALLETS_DISTINTOS,
        SUM(dur_s) AS SEG_TOTAL
    FROM calc
    GROUP BY
        ALMACEN,
        COPECREA,
        OPERARIO,
        CDESCRIP
)
SELECT
    ALMACEN,
    COPECREA,
    OPERARIO,
    CDESCRIP AS OPERACION,
    PRIMER_MOV,
    ULTIMO_MOV,
    MINUTOS_ACTIVOS,
    LINEAS,
    CANTIDAD_TOTAL,
    PESO_TOTAL,
    PALLETS_DISTINTOS,
    ROUND(SEG_TOTAL / 3600, 2) AS HS_TOTALES,
    ROUND(CANTIDAD_TOTAL / NULLIF(SEG_TOTAL / 3600, 0), 2) AS CANTIDAD_HORA,
    ROUND(PESO_TOTAL / NULLIF(SEG_TOTAL / 3600, 0), 2) AS KG_HORA,
    CASE
        WHEN ULTIMO_MOV >= SYSDATE - (10 / 1440) THEN 'ONLINE'
        ELSE 'INACTIVO'
    END AS ESTADO
FROM agg
ORDER BY
    ALMACEN,
    COPECREA,
    OPERACION
"""

QUERY_PRODUCTIVIDAD_ONLINE_DETAIL = """
SELECT
    NVL(SUB1.DESCDIVI, 'SIN MAPEAR') AS ALMACEN,
    A.COPECREA,
    B.NOMBRE AS OPERARIO,
    UPPER(A.CDESCRIP) AS OPERACION,
    A.FCREAREG AS FH_MOVIMIENTO,
    A.CZONAORI AS ZONA_ORIGEN,
    A.CUBIORIG AS UBIC_ORIGEN,
    A.CNUPALET AS NRO_PALLET,
    A.CNPEDIDO AS PEDIDO,
    A.QCANTIDA AS CANTIDAD,
    A.QPESOREG AS PESO
FROM F132HIST A
LEFT JOIN PV_LEGAJO B
  ON A.COPECREA = B.LEGAJO
LEFT JOIN (
    SELECT DISTINCT CZONALMA, DESCDIVI
    FROM VW_UBICACIONES_DIVISION
) SUB1
  ON SUB1.CZONALMA = A.CZONAORI
WHERE A.FCREAREG >= TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS')
  AND A.FCREAREG <= TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS')
ORDER BY A.COPECREA, A.FCREAREG
"""

QUERY_GESTION_PRODUCTIVIDAD_PICKING = """
SELECT * FROM (
SELECT
    NVL(SUB1.DESCDIVI, 'SIN MAPEAR') AS ALMACEN,
    A.COPECREA,
    B.NOMBRE AS OPERARIO,
    UPPER(A.CDESCRIP) AS OPERACION,
    A.FCREAREG AS FH_MOVIMIENTO,
    A.CZONAORI AS ZONA_ORIGEN,
    A.CUBIORIG AS UBIC_ORIGEN,
    A.CNUPALET AS NRO_PALLET,
    A.CNPEDIDO AS PEDIDO,
    A.QCANTIDA AS CANTIDAD,
    A.QPESOREG AS PESO,
    'F132HIST' AS SOURCE_TABLE
FROM F132HIST A
LEFT JOIN PV_LEGAJO B
  ON A.COPECREA = B.LEGAJO
LEFT JOIN (
    SELECT DISTINCT CZONALMA, DESCDIVI
    FROM VW_UBICACIONES_DIVISION
) SUB1
  ON SUB1.CZONALMA = A.CZONAORI
WHERE A.FCREAREG >= TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS')
  AND A.FCREAREG <= TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS')
  AND UPPER(A.CDESCRIP) IN ('PICKING', 'ENTREGA DE EQUIPO', 'DEVOLUCION DE EQUIPO')
UNION ALL
SELECT
    NVL(SUB1.DESCDIVI, 'SIN MAPEAR') AS ALMACEN,
    A.COPECREA,
    B.NOMBRE AS OPERARIO,
    UPPER(A.CDESCRIP) AS OPERACION,
    A.FCREAREG AS FH_MOVIMIENTO,
    A.CZONAORI AS ZONA_ORIGEN,
    A.CUBIORIG AS UBIC_ORIGEN,
    A.CNUPALET AS NRO_PALLET,
    A.CNPEDIDO AS PEDIDO,
    A.QCANTIDA AS CANTIDAD,
    A.QPESOREG AS PESO,
    'F132HIST_HIST' AS SOURCE_TABLE
FROM F132HIST_HIST A
LEFT JOIN PV_LEGAJO B
  ON A.COPECREA = B.LEGAJO
LEFT JOIN (
    SELECT DISTINCT CZONALMA, DESCDIVI
    FROM VW_UBICACIONES_DIVISION
) SUB1
  ON SUB1.CZONALMA = A.CZONAORI
WHERE A.FCREAREG >= TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS')
  AND A.FCREAREG <= TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS')
  AND UPPER(A.CDESCRIP) IN ('PICKING', 'ENTREGA DE EQUIPO', 'DEVOLUCION DE EQUIPO')
)
ORDER BY COPECREA, FH_MOVIMIENTO
"""

QUERY_PICKING_TIEMPOS_MUERTOS_DETAIL = """
SELECT
    A.FCREAREG AS FH_MOVIMIENTO,
    A.CNUPALET AS NRO_PALLET,
    A.CNPEDIDO AS PEDIDO,
    A.COPECREA,
    B.NOMBRE AS OPERARIO,
    UPPER(A.CDESCRIP) AS OPERACION,
    NVL(SUB1.DESCDIVI, 'SIN MAPEAR') AS ALMACEN
FROM F132HIST A
LEFT JOIN PV_LEGAJO B
  ON A.COPECREA = B.LEGAJO
LEFT JOIN (
    SELECT DISTINCT CZONALMA, DESCDIVI
    FROM VW_UBICACIONES_DIVISION
) SUB1
  ON SUB1.CZONALMA = A.CZONAORI
WHERE A.FCREAREG >= TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS')
  AND A.FCREAREG <= TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS')
ORDER BY A.COPECREA, A.FCREAREG
"""

QUERY_PICKING_TNC_DETAIL = """
SELECT
    A.LEGAJO,
    A.LOTEINFORMACION AS FECHA_INICIO,
    A.CODIGO AS CODIGO_TNC,
    B.DESCRIPCION AS DESCRIPCION_TNC,
    TRUNC(A.TIEMPOMAXIMO / 60) AS MINUTOS_TOPE,
    CASE
        WHEN A.ESTADO != 0 THEN A.TIEMPOREAL
        ELSE ((SYSDATE - A.LOTEINFORMACION) * 86400)
    END AS TIEMPO_ACUMULADO
FROM F957ATNC A
JOIN F956MTNC B
  ON A.EMPRESA = B.EMPRESA
 AND A.ALMACEN = B.ALMACEN
 AND A.CODIGO = B.CODIGO
WHERE A.LOTEINFORMACION >= TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS')
  AND A.LOTEINFORMACION <= TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS')
  AND UPPER(TRIM(B.DESCRIPCION)) <> 'FIN DEL TURNO'
ORDER BY A.LEGAJO, A.LOTEINFORMACION
"""

QUERY_TNC_MASTER = """
SELECT
    B.CODIGO AS CODIGO_TNC,
    A.CODIGO AS CODIGO_PRODUCTIVIDAD,
    B.DESCRIPCION AS DESCRIPCION_TNC,
    TRUNC(B.DURACION / 60) AS DURACION_MINUTOS_WF,
    TRUNC(A.TIEMPO_MAXIMO / 60) AS DURACION_MINUTOS_PRODUCTIVIDAD,
    A.TIENE_TIEMPO_MAXIMO,
    A.TIENE_TOLERANCIA_X_EXCESO,
    TRUNC(A.TOLERANCIA_X_EXCESO / 60) AS TOLERANCIA_X_EXCESO,
    A.CANTIDAD_DE_OCURRENCIAS,
    B.REQUIEREAUTORIZACION,
    B.TIPOTNC
FROM F956MTNC B
LEFT JOIN PV_FUNCION A
  ON REGEXP_LIKE(A.CODIGO, '^RF-TNC-[0-9]+$')
 AND TO_NUMBER(REPLACE(A.CODIGO, 'RF-TNC-', '')) = B.CODIGO
ORDER BY B.CODIGO
"""

QUERY_TNC_MONITOR = """
WITH BASE AS (
    SELECT
        A.EMPRESA,
        A.ALMACEN,
        A.LEGAJO,
        A.CODIGO AS CODIGO_TNC,
        A.LOTEINFORMACION,
        A.ULTIMAMODIFICACION,
        TO_CHAR(A.LOTEINFORMACION, 'YYYY-MM-DD') AS DIA_TNC,
        B.DESCRIPCION AS TNC,
        A.ESTADO,
        TRUNC(
            CASE
                WHEN A.ESTADO <> 0 THEN A.TIEMPOREAL / 60
                ELSE (SYSDATE - A.LOTEINFORMACION) * 1440
            END
        ) AS MINUTOS_CONSUMIDOS,
        TRUNC(A.TIEMPOMAXIMO / 60) AS MINUTOS_TOPE
    FROM F957ATNC A
    JOIN F956MTNC B
      ON A.EMPRESA = B.EMPRESA
     AND A.ALMACEN = B.ALMACEN
     AND A.CODIGO = B.CODIGO
    WHERE A.LOTEINFORMACION >= TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS')
      AND A.LOTEINFORMACION < TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS')
      AND A.CODIGO <> 62
      AND UPPER(TRIM(B.DESCRIPCION)) <> 'FIN DEL TURNO'
)
SELECT
    A.EMPRESA,
    A.ALMACEN,
    A.LEGAJO,
    C.NOMBRE AS OPERARIO,
    C.AREA_PERS_TXT AS AREA,
    C.PUESTO AS PUESTO,
    C.FOTO AS FOTO,
    A.CODIGO_TNC,
    A.DIA_TNC,
    TO_CHAR(LOTEINFORMACION, 'YYYY-MM-DD HH24:MI:SS') AS LOTEINFORMACION_TS,
    TO_CHAR(ULTIMAMODIFICACION, 'YYYY-MM-DD HH24:MI:SS') AS ULTIMAMODIFICACION_TS,
    TO_CHAR(LOTEINFORMACION, 'HH24:MI:SS') AS INICIO,
    CASE
        WHEN ESTADO = 0 THEN NULL
        WHEN ULTIMAMODIFICACION = LOTEINFORMACION THEN NULL
        ELSE TO_CHAR(ULTIMAMODIFICACION, 'HH24:MI:SS')
    END AS FIN,
    TNC,
    CASE
        WHEN ESTADO = 0 THEN 'Activo'
        ELSE 'Finalizado'
    END AS ESTADO,
    MINUTOS_CONSUMIDOS AS MINUTOS,
    MINUTOS_TOPE AS TOPE,
    MINUTOS_CONSUMIDOS - MINUTOS_TOPE AS DIFERENCIA,
    CASE
        WHEN MINUTOS_CONSUMIDOS <= MINUTOS_TOPE OR MINUTOS_TOPE = 0 THEN 'Dentro de tope'
        ELSE 'Excedido'
    END AS ESTADO_TIEMPO
FROM BASE A
LEFT JOIN (
    SELECT
        CASE
            WHEN REGEXP_LIKE(TRIM(LEGAJO), '^[0-9]+$') THEN TO_NUMBER(TRIM(LEGAJO))
        END AS LEGAJO_NUM,
        NOMBRE,
        AREA_PERS_TXT,
        PUESTO,
        FOTO
    FROM WF_ACTIVE_EMPLOYEE
) C
  ON A.LEGAJO = C.LEGAJO_NUM
ORDER BY LOTEINFORMACION DESC
"""

QUERY_PICKING_ANALISIS_DETAIL = """
SELECT
    NVL(SUB1.DESCDIVI, 'SIN MAPEAR') AS ALMACEN,
    A.COPECREA,
    B.NOMBRE AS OPERARIO,
    A.FCREAREG AS FH_MOVIMIENTO,
    A.CZONAORI AS ZONA_ORIGEN,
    A.CUBIORIG AS UBIC_ORIGEN,
    A.CNUPALET AS NRO_PALLET,
    A.QCANTIDA AS CANTIDAD,
    A.QPESOREG AS PESO,
    A.CREFEREN AS REFERENCIA
FROM F132HIST A
LEFT JOIN PV_LEGAJO B
  ON A.COPECREA = B.LEGAJO
LEFT JOIN (
    SELECT DISTINCT CZONALMA, DESCDIVI
    FROM VW_UBICACIONES_DIVISION
) SUB1
  ON SUB1.CZONALMA = A.CZONAORI
WHERE A.FCREAREG >= TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS')
  AND A.FCREAREG <= TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS')
  AND UPPER(A.CDESCRIP) = 'PICKING'
ORDER BY A.COPECREA, A.FCREAREG
"""

QUERY_PICKING_UBICACIONES_HIST = """
WITH UBICS AS (
    SELECT CUBIORIG
    FROM F132HIST_HIST A
    WHERE UPPER(CDESCRIP) = 'PICKING'
      AND CUBIORIG IS NOT NULL
)
SELECT DISTINCT CUBIORIG AS UBICACION_CODIGO
FROM UBICS
ORDER BY CUBIORIG
"""

SYSTEM_PRODUCTIVIDAD_ANALISIS = (
    "Sos un analista operativo senior de un centro de distribucion.\n"
    "Recibis un resumen interno de productividad de operarios de picking, "
    "incluyendo productividad general, por zona y comparativas historicas.\n"
    "Tu tarea es detectar hallazgos accionables y explicar que esta pasando.\n"
    "Responde SOLO con JSON valido, sin markdown ni texto extra:\n"
    '{"resumen":"una oracion ejecutiva",'
    '"hallazgos":["hallazgo 1","hallazgo 2","hallazgo 3"],'
    '"recomendaciones":["accion 1","accion 2","accion 3"]}\n'
    "Usa solo la informacion provista. No inventes causas externas no observables. "
    "Menciona operarios solo si aparecen en el contexto."
)

SYSTEM_PICKING_ANALISIS_IA = (
    "Actuas como supervisor operativo de picking y jefe de logistica. "
    "Tu objetivo es decidir que accion tomar ahora, no explicar el tablero.\n"
    "Recibis un resumen calculado localmente sobre productividad bruta, dificultad asignada, "
    "productividad ajustada, ranking bruto, ranking ajustado, inequidades y comparaciones justas entre operarios.\n"
    "Reglas estrictas:\n"
    "- Priorizá accion operativa concreta sobre explicacion.\n"
    "- Devolve maximo 3 acciones.\n"
    "- No devuelvas dos acciones para el mismo operario/zona en mirar.\n"
    "- Si un mismo operario/zona tiene varias senales, fusiona validaciones en una sola accion priorizada.\n"
    "- Cada accion debe poder ejecutarla un supervisor en menos de 5 minutos.\n"
    "- No inventes causas externas ni razones no presentes en los datos.\n"
    "- No atribuyas intencion, culpa, actitud ni falta de esfuerzo.\n"
    "- No recomiendes sanciones.\n"
    "- No repitas metricas visibles salvo un dato clave en porque.\n"
    "- Diferencia siempre tipo: operario, asignacion, sistema o sin_evidencia.\n"
    "- Si el bajo rendimiento coincide con dificultad alta o mala asignacion, usa tipo asignacion.\n"
    "- Si el operario cae en ranking ajustado con dificultad baja/media y baja productividad, usa tipo operario.\n"
    "- Si varios operarios de la misma zona caen a la vez, usa tipo sistema.\n"
    "- Si faltan datos, hay pocos movimientos o comparacion debil, usa tipo sin_evidencia y propone validacion concreta.\n"
    "- Solo usa monitorear si no hay otra accion posible.\n"
    "Responde SOLO con JSON valido, sin markdown ni texto extra:\n"
    '{"acciones":[{"prioridad":"alta|media|baja",'
    '"accion":"accion concreta ejecutable en piso",'
    '"mirar":"operario/zona especifico",'
    '"tipo":"operario|asignacion|sistema|sin_evidencia",'
    '"porque":"dato puntual que lo justifica",'
    '"urgencia":"ahora|proxima_hora"}]}'
)

PICKING_ANALISIS_IA_PROMPT_VERSION = "picking-operativo-v3"
HOURLY_TREND_IA_PROMPT_VERSION = "hourly-operativo-v2"
ONLINE_OPERATIVO_IA_PROMPT_VERSION = "online-operativo-v1"
TURNO_EVALUACION_IA_PROMPT_VERSION = "turno-evaluacion-v1"
PICKING_CACHE_CLOSED_TURN_TOLERANCE_MINUTES = 30
SQLITE_BUSY_TIMEOUT_SECONDS = 30
SQLITE_BUSY_TIMEOUT_MS = SQLITE_BUSY_TIMEOUT_SECONDS * 1000
_SQLITE_WRITE_LOCK = asyncio.Lock()

SYSTEM_HOURLY_TREND_IA = (
    "Actuas como supervisor operativo de picking en tiempo real. "
    "Tu objetivo es decidir donde intervenir primero, no explicar el heatmap.\n"
    "Recibis KPIs del turno o rango filtrado, bultos por hora, operarios activos por hora, "
    "ranking de atencion, horas pico, horas bajas, caidas post pico, concentracion de actividad, "
    "posibles HE y operarios sin actividad final.\n"
    "Reglas estrictas:\n"
    "- Priorizá intervencion operativa concreta.\n"
    "- Devolve maximo 3 acciones.\n"
    "- Cada accion debe poder ejecutarla un supervisor en menos de 5 minutos.\n"
    "- No expliques tendencias si no llevan a una accion.\n"
    "- No confirmes HE; usa validar posible HE.\n"
    "- No interpretes celda vacia como ausencia fisica; significa sin movimiento WMS registrado.\n"
    "- No atribuyas intencion, culpa ni actitud.\n"
    "- Si varios operarios caen en la misma zona o franja, usa tipo sistema.\n"
    "- Si un solo operario cae o queda sin movimiento, usa tipo operario o asignacion segun los datos.\n"
    "- Si el patron sugiere falta de tarea, fin de carga o reasignacion, usa tipo asignacion.\n"
    "- Si el filtro deja pocos datos, usa tipo sin_evidencia y propone validacion concreta.\n"
    "- Solo usa monitorear si no hay otra accion posible.\n"
    "Responde SOLO con JSON valido, sin markdown ni texto extra:\n"
    '{"acciones":[{"prioridad":"alta|media|baja",'
    '"accion":"accion concreta ejecutable en piso",'
    '"mirar":"operario/zona especifico",'
    '"tipo":"operario|asignacion|sistema|sin_evidencia",'
    '"porque":"dato puntual que lo justifica",'
    '"urgencia":"ahora|proxima_hora"}]}'
)

SYSTEM_PRODUCTIVIDAD_ONLINE_IA = (
    "Actuas como supervisor operativo de picking en tiempo real. "
    "Tu objetivo es priorizar acciones inmediatas con datos online de Oracle, no explicar la grilla.\n"
    "Recibis filas agregadas por operario, operacion y almacen con ranking por operacion, score, participacion, "
    "productividad actual, promedio de operacion, nivel hoy, ultimo movimiento y minutos desde ultimo movimiento.\n"
    "Reglas estrictas:\n"
    "- Priorizá accion operativa concreta.\n"
    "- Devolve maximo 3 acciones.\n"
    "- Cada accion debe poder ejecutarla un supervisor en menos de 5 minutos.\n"
    "- Compara operarios solo dentro de la misma operacion.\n"
    "- No mezcles operaciones para concluir desempeño.\n"
    "- No atribuyas intencion, culpa ni actitud.\n"
    "- No recomiendes sanciones.\n"
    "- No tomes productividad alta con bajo volumen como desempeño confirmado.\n"
    "- Si hay pocos minutos activos, pocas lineas o bajo volumen, usa tipo sin_evidencia y propone validacion concreta.\n"
    "- Si hay muchos operarios afectados en la misma operacion o almacen, usa tipo sistema.\n"
    "- Si un operario esta bajo el promedio con volumen suficiente, usa tipo operario.\n"
    "- Si el patron sugiere falta de tarea, cambio de asignacion o ultimo movimiento antiguo, usa tipo asignacion.\n"
    "- Solo usa monitorear si no hay otra accion posible.\n"
    "Responde SOLO con JSON valido, sin markdown ni texto extra:\n"
    '{"acciones":[{"prioridad":"alta|media|baja",'
    '"accion":"accion concreta ejecutable en piso",'
    '"mirar":"operario/zona especifico",'
    '"tipo":"operario|asignacion|sistema|sin_evidencia",'
    '"porque":"dato puntual que lo justifica",'
    '"urgencia":"ahora|proxima_hora"}]}'
)

SYSTEM_TURNO_EVALUACION_IA = (
    "Actuas como jefe operativo explicando el cierre de turno en lenguaje simple. "
    "Tu objetivo es decir si estuvo mejor, peor o parecido al historico, y por que.\n"
    "Recibis un diagnostico matematico ya calculado: turno actual, baseline historico, variaciones y factores. "
    "No inventes datos y no atribuyas culpa, actitud ni intencion.\n"
    "Reglas estrictas:\n"
    "- Usa frases cortas, concretas y terrenales.\n"
    "- No uses palabras rebuscadas como cadencia, fluidez, absorcion, diferencial o comparable si podes decirlo simple.\n"
    "- El resumen debe tener maximo 2 frases.\n"
    "- Cada factor debe tener dato de maximo 14 palabras.\n"
    "- Cada accion debe ser concreta y de piso.\n"
    "- Si hay pocos turnos historicos, decilo simple: poca base historica.\n"
    "- Devolve maximo 3 factores y maximo 2 acciones.\n"
    "Responde SOLO con JSON valido, sin markdown ni texto extra:\n"
    '{"resultado":{"estado":"mejor|peor|similar|sin_base",'
    '"titular":"frase corta",'
    '"resumen":"maximo 2 frases simples",'
    '"confianza":"alta|media|baja"},'
    '"factores":[{"nombre":"factor","impacto":"positivo|negativo|neutro",'
    '"dato":"dato breve","explicacion":"frase muy corta"}],'
    '"acciones":[{"prioridad":"alta|media|baja","accion":"accion concreta",'
    '"porque":"dato breve"}]}'
)


class AnalisisIARequest(BaseModel):
    provider: str | None = None
    resumen_interno: dict[str, Any]
    force_refresh: bool = False


class PickingAnalisisIARequest(BaseModel):
    provider: str | None = None
    analisis_base: dict[str, Any]
    force_refresh: bool = False


class HourlyTrendIARequest(BaseModel):
    provider: str | None = None
    resumen: dict[str, Any]
    force_refresh: bool = False


class OnlineOperativoIARequest(BaseModel):
    provider: str | None = None
    resumen: dict[str, Any]
    force_refresh: bool = False


class TurnoEvaluacionIARequest(BaseModel):
    provider: str | None = None
    evaluacion: dict[str, Any]
    force_refresh: bool = False


class XlsxExportColumn(BaseModel):
    key: str
    label: str


class XlsxExportRequest(BaseModel):
    filename: str = "vigia_export.xlsx"
    sheet_name: str = "Datos"
    columns: list[XlsxExportColumn]
    rows: list[dict[str, Any]]


def _parse_dt(value: str, field_name: str) -> datetime:
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"{field_name} debe tener formato YYYY-MM-DD HH:MM:SS",
        )


def _normalize_turno(turno: str) -> str:
    raw = unicodedata.normalize("NFD", (turno or "").strip().lower())
    raw = "".join(ch for ch in raw if unicodedata.category(ch) != "Mn")
    if "man" in raw:
        return "manana"
    if "tar" in raw:
        return "tarde"
    if "noc" in raw:
        return "noche"
    raise HTTPException(status_code=400, detail=f"Turno no reconocido: {turno}")


def _normalize_operacion_name(value: str) -> str:
    raw = unicodedata.normalize("NFD", (value or "").strip().upper())
    raw = "".join(ch for ch in raw if unicodedata.category(ch) != "Mn")
    return " ".join(raw.split())


def _allowed_online_operations() -> set[str]:
    raw = os.getenv("PRODUCTIVIDAD_ONLINE_OPERACIONES", "").strip()
    source = raw.split(",") if raw else DEFAULT_PRODUCTIVIDAD_ONLINE_OPERACIONES
    return {
        normalized
        for item in source
        for normalized in [_normalize_operacion_name(item)]
        if normalized
    }


def _turn_label(turno_key: str) -> str:
    return {
        "manana": "Mañana",
        "tarde": "Tarde",
        "noche": "Noche",
    }.get(turno_key, turno_key)


def _turn_range_for_date(fecha: str, turno: str) -> tuple[str, str, str]:
    try:
        base_date = datetime.strptime(fecha, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="fecha debe tener formato YYYY-MM-DD")

    turno_key = _normalize_turno(turno)
    if turno_key == "manana":
        start_dt = base_date.replace(hour=6, minute=0, second=0)
        end_dt = base_date.replace(hour=14, minute=0, second=0)
    elif turno_key == "tarde":
        start_dt = base_date.replace(hour=14, minute=0, second=0)
        end_dt = base_date.replace(hour=22, minute=0, second=0)
    else:
        start_dt = base_date.replace(hour=22, minute=0, second=0)
        end_dt = (base_date + timedelta(days=1)).replace(hour=6, minute=0, second=0)

    return (
        turno_key,
        start_dt.strftime("%Y-%m-%d %H:%M:%S"),
        end_dt.strftime("%Y-%m-%d %H:%M:%S"),
    )


def _turn_finished(fecha_hasta: str, now: datetime | None = None) -> bool:
    end_dt = _parse_dt(fecha_hasta, "fecha_hasta")
    return end_dt <= (now or datetime.now())


def _safe_float(value: Any) -> float:
    if value is None:
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _safe_str(value: Any, default: str = "Sin dato") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _duration_hours(dt_min: datetime | None, dt_max: datetime | None) -> float:
    if not dt_min or not dt_max:
        return 0.0
    seconds = max((dt_max - dt_min).total_seconds(), 0)
    return round(seconds / 3600, 2)


def _productivity(total: float, hours: float) -> float:
    if hours <= 0:
        return 0.0
    return round(total / hours, 2)


def _rango_key(fecha_desde: str, fecha_hasta: str) -> str:
    return f"{fecha_desde}|{fecha_hasta}"


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(value, high))


def _parse_ubic_origen(value: str) -> tuple[str, int, int] | None:
    raw = _safe_str(value, "")
    if len(raw) < 5:
        return None
    pasillo = raw[:3]
    resto = raw[3:]
    if len(resto) < 2:
        return None
    try:
        nposlarg = int(resto[-1])
        chuecopa = int(resto[:-1])
    except ValueError:
        return None
    return pasillo, chuecopa, nposlarg


def _counter_top(counter: dict[str, int], default: str = "Sin dato") -> str:
    if not counter:
        return default
    return sorted(counter.items(), key=lambda item: (-item[1], item[0]))[0][0]


def _picking_cache_row_uid(
    fecha: str,
    turno_key: str,
    fh_movimiento: str,
    copecrea: str,
    ubic_origen: str,
    nro_pallet: str,
    cantidad: float,
) -> str:
    raw = "|".join([
        fecha or "",
        turno_key or "",
        fh_movimiento or "",
        copecrea or "",
        ubic_origen or "",
        nro_pallet or "",
        f"{cantidad:.4f}",
    ])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _online_cache_row_uid(
    fecha: str,
    turno_key: str,
    fh_movimiento: str,
    copecrea: str,
    operacion: str,
    nro_pallet: str,
    cantidad: float,
) -> str:
    raw = "|".join([
        fecha or "",
        turno_key or "",
        fh_movimiento or "",
        copecrea or "",
        operacion or "",
        nro_pallet or "",
        f"{cantidad:.4f}",
    ])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash_payload(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _normalize_action_target(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", _safe_str(value, "Operacion filtrada"))
    ascii_value = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    compact = " ".join(ascii_value.upper().replace(" - ", " ").replace("/", " ").split())
    return compact or "OPERACION FILTRADA"


def _merge_operational_action(existing: dict[str, str], incoming: dict[str, str]) -> dict[str, str]:
    priority_rank = {"alta": 0, "media": 1, "baja": 2}
    urgency_rank = {"ahora": 0, "proxima_hora": 1}
    type_rank = {"sistema": 0, "asignacion": 1, "operario": 2, "sin_evidencia": 3}
    merged = dict(existing)
    if priority_rank.get(incoming["prioridad"], 9) < priority_rank.get(merged["prioridad"], 9):
        merged["prioridad"] = incoming["prioridad"]
    if urgency_rank.get(incoming["urgencia"], 9) < urgency_rank.get(merged["urgencia"], 9):
        merged["urgencia"] = incoming["urgencia"]
    if type_rank.get(incoming["tipo"], 9) < type_rank.get(merged["tipo"], 9):
        merged["tipo"] = incoming["tipo"]
    if incoming["accion"] and incoming["accion"] not in merged["accion"]:
        merged["accion"] = f"{merged['accion']} Tambien validar: {incoming['accion']}"
    if incoming["porque"] and incoming["porque"] not in merged["porque"]:
        merged["porque"] = f"{merged['porque']} Ademas: {incoming['porque']}"
    return merged


def _normalize_operational_ai_payload(parsed: Any) -> dict[str, Any]:
    if not isinstance(parsed, dict):
        parsed = {}
    raw_actions = parsed.get("acciones")
    if not isinstance(raw_actions, list):
        raw_actions = []

    allowed_prioridad = {"alta", "media", "baja"}
    allowed_tipo = {"operario", "asignacion", "sistema", "sin_evidencia"}
    allowed_urgencia = {"ahora", "proxima_hora"}
    actions_by_target: dict[str, dict[str, str]] = {}
    ordered_targets = []
    for raw in raw_actions:
        if not isinstance(raw, dict):
            continue
        prioridad = _safe_str(raw.get("prioridad"), "media").lower()
        tipo = _safe_str(raw.get("tipo"), "sin_evidencia").lower()
        urgencia = _safe_str(raw.get("urgencia"), "proxima_hora").lower()
        action = {
            "prioridad": prioridad if prioridad in allowed_prioridad else "media",
            "accion": _safe_str(raw.get("accion"), "Validar el caso con el supervisor de piso antes de intervenir."),
            "mirar": _safe_str(raw.get("mirar"), "Operacion filtrada"),
            "tipo": tipo if tipo in allowed_tipo else "sin_evidencia",
            "porque": _safe_str(raw.get("porque"), "No hay evidencia suficiente para una causa unica."),
            "urgencia": urgencia if urgencia in allowed_urgencia else "proxima_hora",
        }
        target_key = _normalize_action_target(action["mirar"])
        if target_key in actions_by_target:
            actions_by_target[target_key] = _merge_operational_action(actions_by_target[target_key], action)
        else:
            ordered_targets.append(target_key)
            actions_by_target[target_key] = action

    actions = [actions_by_target[target] for target in ordered_targets]

    if not actions:
        actions.append(
            {
                "prioridad": "media",
                "accion": "Validar datos visibles, filtro aplicado y captura WMS antes de decidir una reasignacion.",
                "mirar": "Operacion filtrada",
                "tipo": "sin_evidencia",
                "porque": "La IA no devolvio acciones operativas validas con los datos recibidos.",
                "urgencia": "proxima_hora",
            }
        )
    return {"acciones": actions[:3]}


def _productive_db_local_only_enabled() -> bool:
    return os.getenv("PRODUCTIVE_DB_LOCAL_ONLY", "0").strip().lower() in {"1", "true", "yes", "si"}


def _query_productive_db_sql(query: str, *, fecha_desde: str, fecha_hasta: str, legajo: str | None = None, raw_sql: bool = False, timeout_seconds: int | None = None) -> list[dict[str, Any]]:
    if _productive_db_local_only_enabled():
        raise RuntimeError(
            "La BD productiva Oracle esta temporalmente bloqueada por configuracion. "
            "El sistema esta operando en modo solo local."
        )

    if os.getenv("PRODUCTIVE_DB_USE_JDBC", "1").strip().lower() in {"1", "true", "yes", "si"}:
        return _query_productive_db_via_jdbc(query, fecha_desde, fecha_hasta, legajo=legajo, raw_sql=raw_sql, timeout_seconds=timeout_seconds)

    try:
        import oracledb
    except ImportError as exc:
        raise RuntimeError(
            "Falta instalar la dependencia 'oracledb'. Agregala al entorno del servidor."
        ) from exc

    user = os.getenv("PRODUCTIVE_DB_USER", "").strip()
    password = os.getenv("PRODUCTIVE_DB_PASSWORD", "").strip()
    host = os.getenv("PRODUCTIVE_DB_HOST", "").strip()
    port = os.getenv("PRODUCTIVE_DB_PORT", "1521").strip()
    service_name = os.getenv("PRODUCTIVE_DB_SERVICE_NAME", "").strip()

    if not all([user, password, host, service_name]):
        raise RuntimeError(
            "Faltan variables de conexion a BD productiva: "
            "PRODUCTIVE_DB_USER, PRODUCTIVE_DB_PASSWORD, PRODUCTIVE_DB_HOST, "
            "PRODUCTIVE_DB_SERVICE_NAME."
        )

    dsn = os.getenv("PRODUCTIVE_DB_DSN", "").strip()
    if not dsn:
        dsn = oracledb.makedsn(host=host, port=int(port), service_name=service_name)

    client_lib_dir = os.getenv("PRODUCTIVE_DB_CLIENT_LIB_DIR", "").strip()
    if client_lib_dir:
        try:
            oracledb.init_oracle_client(lib_dir=client_lib_dir)
        except Exception as exc:
            msg = str(exc)
            if "DPI-1050" in msg:
                raise RuntimeError(
                    "El cliente Oracle configurado es demasiado viejo. "
                    "python-oracledb requiere Oracle Client 11.2 o superior para modo thick. "
                    f"Ruta actual: {client_lib_dir}"
                ) from exc
            if "init_oracle_client()" in msg and "already been initialized" in msg:
                pass
            else:
                raise RuntimeError(
                    "No se pudo inicializar el cliente Oracle en modo thick. "
                    f"Ruta configurada: {client_lib_dir}. Error: {msg}"
                ) from exc

    connection = oracledb.connect(user=user, password=password, dsn=dsn)
    try:
        if timeout_seconds is not None:
            connection.call_timeout = timeout_seconds * 1000
        cursor = connection.cursor()
        bind_values: dict[str, Any] = {}
        if ":fecha_desde" in query:
            bind_values["fecha_desde"] = fecha_desde
        if ":fecha_hasta" in query:
            bind_values["fecha_hasta"] = fecha_hasta
        if ":legajo" in query:
            bind_values["legajo"] = legajo
        if bind_values:
            cursor.execute(query, bind_values)
        else:
            cursor.execute(query)
        columns = [col[0] for col in cursor.description]
        rows = []
        for row in cursor.fetchall():
            rows.append(dict(zip(columns, row)))
        return rows
    finally:
        try:
            cursor.close()
        except Exception:
            pass
        connection.close()


def _query_productive_db(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_PRODUCTIVIDAD,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


def query_productive_db_plantel(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_PLANTEL_OPERATIVO,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


def query_productive_db_online(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_PRODUCTIVIDAD_ONLINE_DETAIL,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


QUERY_DAILY_PRODUCTIVIDAD_RAW = """
WITH LEGAJOS AS (
  SELECT DISTINCT COPECREA AS LEGAJO
  FROM f132hist A
  WHERE A.FCREAREG >= TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS')
    AND A.FCREAREG <= TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS')
    AND CDESCRIP IN (
      'Picking',
      'GUARADO PALETS ENTRADA',
      'EXTRACCION DE REAPROS',
      'EXTRACCION TRASPASOS',
      'SURTIDO P.COMPLETOS',
      'REVISION PALETS ENTRADA'
    )
),
mdiv AS (
  SELECT
    s.CREFEREN,
    CASE d.CDIVISIO
      WHEN 1 THEN 'SECOS'
      WHEN 2 THEN 'REFRIGERADOS'
      WHEN 6 THEN 'NOA'
      WHEN 4 THEN 'REFRIGERADOS'
    END AS ALMACEN
  FROM f602asec s
  JOIN F601SECT d
    ON d.CNSECTOR = s.CNSECTOR
   AND s.CALMACEN = d.CALMACEN
  WHERE s.CALMACEN = '93'
),
PRE AS (
  SELECT
    b.*,
    l.DESC_FUNCION,
    emp.FEC_ING,
    CASE
      WHEN UPPER(TRIM(B.CZONAORI)) = 'T06'
        OR (B.CZONAORI IS NOT NULL AND INSTR(UPPER(TRIM(B.CZONAORI)), 'T') > 0)
        THEN 'REFRIGERADOS'
      ELSE NVL(
        c.ALMACEN,
        CASE SUB1.CDIVISIO
          WHEN 1 THEN 'SECOS'
          WHEN 2 THEN 'REFRIGERADOS'
          WHEN 6 THEN 'NOA'
          WHEN 4 THEN 'REFRIGERADOS'
        END
      )
    END AS ALMACEN
  FROM LEGAJOS A
  JOIN f132hist B
    ON A.LEGAJO = B.COPECREA
  LEFT JOIN PV_LEGAJO l
    ON TO_CHAR(l.LEGAJO) = TO_CHAR(B.COPECREA)
  LEFT JOIN (
    SELECT
      NVL(NULLIF(LTRIM(TRIM(TO_CHAR(Legajo)), '0'), ''), '0') AS LEGAJO_KEY,
      MAX(Fec_ing) AS FEC_ING
    FROM WF_ACTIVE_EMPLOYEE
    GROUP BY NVL(NULLIF(LTRIM(TRIM(TO_CHAR(Legajo)), '0'), ''), '0')
  ) emp
    ON emp.LEGAJO_KEY = NVL(NULLIF(LTRIM(TRIM(TO_CHAR(B.COPECREA)), '0'), ''), '0')
  LEFT JOIN (
    SELECT DISTINCT CZONALMA, CDIVISIO
    FROM VW_UBICACIONES_DIVISION
  ) SUB1
    ON SUB1.CZONALMA = B.CZONAORI
  LEFT JOIN mdiv c
    ON c.CREFEREN = B.CREFEREN
  WHERE B.FCREAREG >= TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS')
    AND B.FCREAREG <= TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS')
)
SELECT A.*
FROM PRE A
ORDER BY FCREAREG
"""


def query_productive_db_daily_productividad_raw(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_DAILY_PRODUCTIVIDAD_RAW,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


QUERY_DAILY_PICKING_REAL = """
WITH prm AS (
  SELECT
    TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS') AS p_from,
    TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS') AS p_to,
    15 AS tol_min
  FROM dual
),
leg AS (
  SELECT DISTINCT h.COPECREA
  FROM f132hist h
  WHERE h.FCREAREG >= (SELECT p_from FROM prm)
    AND h.FCREAREG <  (SELECT p_to FROM prm)
    AND h.CDESCRIP = 'Picking'
),
bas AS (
  SELECT
    h.COPECREA,
    h.FCREAREG,
    h.CDESCRIP,
    h.QCANTIDA,
    h.CZONAORI,
    LAG(h.FCREAREG) OVER (
      PARTITION BY h.COPECREA
      ORDER BY h.FCREAREG, h.ROWID
    ) AS f_prev,
    pv.TURNO AS tur_pv
  FROM f132hist h
  JOIN leg l
    ON l.COPECREA = h.COPECREA
  LEFT JOIN PV_DIA_LABORAL pv
    ON TO_CHAR(pv.LEGAJO) = TO_CHAR(h.COPECREA)
   AND pv.FECHA = TO_NUMBER(TO_CHAR(h.FCREAREG,'YYYYMMDD'))
  WHERE h.FCREAREG >= (SELECT p_from FROM prm)
    AND h.FCREAREG <  (SELECT p_to FROM prm) + INTERVAL '1' DAY
),
enr AS (
  SELECT
    b.COPECREA,
    b.FCREAREG,
    b.CDESCRIP,
    b.QCANTIDA,
    b.CZONAORI,
    b.f_prev,
    CASE
      WHEN b.f_prev IS NULL THEN 0
      ELSE (b.FCREAREG - b.f_prev) * 86400
    END AS dur_s,
    CASE
      WHEN TO_CHAR(b.FCREAREG,'HH24MISS') >= TO_CHAR(TO_DATE('06:00:00','HH24:MI:SS') - NUMTODSINTERVAL((SELECT tol_min FROM prm),'MINUTE'),'HH24MISS')
       AND TO_CHAR(b.FCREAREG,'HH24MISS') <  '060000'
       AND b.tur_pv = 1 THEN 'TM'
      WHEN TO_CHAR(b.FCREAREG,'HH24MISS') >= TO_CHAR(TO_DATE('14:00:00','HH24:MI:SS') - NUMTODSINTERVAL((SELECT tol_min FROM prm),'MINUTE'),'HH24MISS')
       AND TO_CHAR(b.FCREAREG,'HH24MISS') <  '140000'
       AND b.tur_pv = 2 THEN 'TT'
      WHEN TO_CHAR(b.FCREAREG,'HH24MISS') >= TO_CHAR(TO_DATE('22:00:00','HH24:MI:SS') - NUMTODSINTERVAL((SELECT tol_min FROM prm),'MINUTE'),'HH24MISS')
       AND TO_CHAR(b.FCREAREG,'HH24MISS') <  '220000'
       AND b.tur_pv = 3 THEN 'TN'
      WHEN TO_CHAR(b.FCREAREG,'HH24MISS') >= '060000'
       AND TO_CHAR(b.FCREAREG,'HH24MISS') <  '140000' THEN 'TM'
      WHEN TO_CHAR(b.FCREAREG,'HH24MISS') >= '140000'
       AND TO_CHAR(b.FCREAREG,'HH24MISS') <  '220000' THEN 'TT'
      ELSE 'TN'
    END AS turno,
    CASE
      WHEN b.tur_pv = 1 THEN 'TM'
      WHEN b.tur_pv = 2 THEN 'TT'
      WHEN b.tur_pv = 3 THEN 'TN'
      WHEN TO_CHAR(b.FCREAREG,'HH24MISS') >= '060000'
       AND TO_CHAR(b.FCREAREG,'HH24MISS') <  '140000' THEN 'TM'
      WHEN TO_CHAR(b.FCREAREG,'HH24MISS') >= '140000'
       AND TO_CHAR(b.FCREAREG,'HH24MISS') <  '220000' THEN 'TT'
      ELSE 'TN'
    END AS turno_base,
    CASE
      WHEN UPPER(TRIM(b.CZONAORI)) = 'T06' THEN 4
      WHEN b.CZONAORI IS NOT NULL
       AND INSTR(UPPER(TRIM(b.CZONAORI)), 'T') > 0 THEN 2
      WHEN UPPER(TRIM(b.CZONAORI)) IN ('N01','N02','N04','N05','N07','N09','N10','N15') THEN 6
      ELSE 1
    END AS division
  FROM bas b
),
ven AS (
  SELECT e.*
  FROM enr e
  WHERE e.FCREAREG >= (SELECT p_from FROM prm)
    AND e.FCREAREG <  (SELECT p_to FROM prm)
),
agt AS (
  SELECT
    m.COPECREA,
    m.turno,
    m.turno_base,
    m.division,
    SUM(m.QCANTIDA) AS bultos_picking,
    SUM(m.dur_s) / 3600 AS hs_picking
  FROM ven m
  WHERE m.CDESCRIP = 'Picking'
  GROUP BY
    m.COPECREA,
    m.turno,
    m.turno_base,
    m.division
)
SELECT
  CASE
    WHEN t.division = 1 THEN 'SECOS'
    WHEN t.division = 2 THEN 'REFRIGERADOS'
    WHEN t.division = 4 THEN 'REFRIGERADOS'
    WHEN t.division = 6 THEN 'NOA'
  END AS ALMACEN,
  t.COPECREA,
  t.turno,
  t.turno_base,
  t.bultos_picking,
  t.hs_picking
FROM agt t
WHERE t.turno = t.turno_base
  AND t.division IN (1, 2, 4, 6)
ORDER BY
  ALMACEN,
  t.COPECREA,
  t.turno
"""


def query_productive_db_daily_picking_real(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_DAILY_PICKING_REAL,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


QUERY_DAILY_RECEPCION_REAL = """
WITH mdiv AS (
  SELECT
    s.CREFEREN,
    d.CDIVISIO
  FROM f602asec s
  JOIN F601SECT d
    ON d.CNSECTOR = s.CNSECTOR
   AND s.CALMACEN = d.CALMACEN
  WHERE s.CALMACEN = '93'
),
Todos AS (
  SELECT
    CASE
      WHEN SUB1.CDIVISIO = 1 OR SUB1.CDIVISIO = 3 THEN 'SECOS'
      WHEN SUB1.CDIVISIO IN (2, 4) THEN 'REFRIGERADOS'
      WHEN SUB1.CDIVISIO = 6 THEN 'NOA'
      ELSE 'OTROS'
    END AS ALMACEN,
    COUNT(DISTINCT h.CNUPALET) AS PALLETS,
    h.COPECREA AS LEGAJO
  FROM f132hist h
  LEFT JOIN mdiv SUB1
    ON SUB1.CREFEREN = h.CREFEREN
  WHERE h.FCREAREG >= TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS')
    AND h.FCREAREG <  TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS')
    AND h.CDESCRIP = 'REVISION PALETS ENTRADA'
    AND h.QCANTIDA > 0
  GROUP BY
    h.COPECREA,
    CASE
      WHEN SUB1.CDIVISIO = 1 OR SUB1.CDIVISIO = 3 THEN 'SECOS'
      WHEN SUB1.CDIVISIO IN (2, 4) THEN 'REFRIGERADOS'
      WHEN SUB1.CDIVISIO = 6 THEN 'NOA'
      ELSE 'OTROS'
    END
)
SELECT
  ALMACEN,
  SUM(PALLETS) AS PALLETS,
  COUNT(DISTINCT LEGAJO) AS LEGAJOS,
  ROUND(SUM(PALLETS) / COUNT(DISTINCT LEGAJO), 2) AS PRODUCCION
FROM Todos
WHERE ALMACEN IN ('SECOS', 'REFRIGERADOS', 'NOA')
GROUP BY ALMACEN
"""


def query_productive_db_daily_recepcion_real(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_DAILY_RECEPCION_REAL,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


QUERY_DAILY_DESPACHO_REAL = """
SELECT
  CASE
    WHEN a.CDIVISIO = 1 OR a.CDIVISIO = 3 THEN 'SECOS'
    WHEN a.CDIVISIO IN (2, 4) THEN 'REFRIGERADOS'
    WHEN a.CDIVISIO = 6 THEN 'NOA'
    ELSE 'OTROS'
  END AS ALMACEN,
  COUNT(DISTINCT a.HOJARUTA) AS VIAJES,
  COUNT(DISTINCT CASE
    WHEN UPPER(TRIM(l.DESC_FUNCION)) IN (
      'ARMADOR REFRI',
      'ARMADOR DE REFRIGERADOS',
      'CARGADOR (REFRIG)',
      'ARMADOR DE SECOS',
      'ARMADOR T06',
      'ARMADOR DE NO ALIMENTOS',
      'ARMADOR',
      'CARGADOR DE SECOS'
    ) THEN a.CARGADOR
  END) AS CARGADORES,
  ROUND(COUNT(DISTINCT a.HOJARUTA) / NULLIF(COUNT(DISTINCT CASE
    WHEN UPPER(TRIM(l.DESC_FUNCION)) IN (
      'ARMADOR REFRI',
      'ARMADOR DE REFRIGERADOS',
      'CARGADOR (REFRIG)',
      'ARMADOR DE SECOS',
      'ARMADOR T06',
      'ARMADOR DE NO ALIMENTOS',
      'ARMADOR',
      'CARGADOR DE SECOS'
    ) THEN a.CARGADOR
  END), 0), 2) AS PRODUCCION
FROM f922traf a
LEFT JOIN PV_LEGAJO l
  ON l.LEGAJO = a.CARGADOR
WHERE a.FECIERRE >= TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS')
  AND a.FECIERRE <  TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS')
  AND a.CALMACEN = '93'
GROUP BY
  CASE
    WHEN a.CDIVISIO = 1 OR a.CDIVISIO = 3 THEN 'SECOS'
    WHEN a.CDIVISIO IN (2, 4) THEN 'REFRIGERADOS'
    WHEN a.CDIVISIO = 6 THEN 'NOA'
    ELSE 'OTROS'
END
"""


QUERY_DAILY_DESPACHO_RAW = """
SELECT DISTINCT
  CASE
    WHEN a.CDIVISIO = 1 OR a.CDIVISIO = 3 THEN 'SECOS'
    WHEN a.CDIVISIO IN (2, 4) THEN 'REFRIGERADOS'
    WHEN a.CDIVISIO = 6 THEN 'NOA'
    ELSE 'OTROS'
  END AS ALMACEN,
  a.HOJARUTA,
  a.CARGADOR,
  l.DESC_FUNCION,
  a.FECIERRE,
  a.CDIVISIO,
  a.CALMACEN
FROM f922traf a
LEFT JOIN PV_LEGAJO l
  ON l.LEGAJO = a.CARGADOR
WHERE a.FECIERRE >= TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS')
  AND a.FECIERRE <  TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS')
  AND a.CALMACEN = '93'
ORDER BY ALMACEN, a.CARGADOR, a.FECIERRE, a.HOJARUTA
"""


def query_productive_db_daily_despacho_real(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_DAILY_DESPACHO_REAL,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


def query_productive_db_daily_despacho_raw(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_DAILY_DESPACHO_RAW,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


QUERY_DAILY_PLANIFICACION = """
WITH mdiv AS (
  SELECT
    s.CREFEREN,
    d.CDIVISIO
  FROM f602asec s
  JOIN F601SECT d
    ON d.CNSECTOR = s.CNSECTOR
   AND s.CALMACEN = d.CALMACEN
  WHERE s.CALMACEN = '93'
),
base AS (
  SELECT
    v.CODIGO AS CODIGODEVIAJE,
    CASE
      WHEN p.TIPO = 'PALLET DE PICKING' THEN 'PICKING'
      WHEN p.TIPO = 'PALLET DE PICKING (CONSOLIDADO)' THEN 'PICKING'
      ELSE 'SURTIDO PALLET COMPLETO'
    END AS TIPO,
    d.PALLET_ID,
    d.CANTIDAD,
    CASE z.CDIVISIO
      WHEN 1 THEN 'SECOS'
      WHEN 2 THEN 'REFRIGERADOS'
      WHEN 4 THEN 'REFRIGERADOS'
      WHEN 6 THEN 'NOA'
      ELSE TO_CHAR(z.CDIVISIO)
    END AS ALMACEN
  FROM TR_VIAJE v
  JOIN TR_CARGAS c
    ON v.CODIGO = c.CODIGODEVIAJE
  JOIN TR_PALLET p
    ON c.NUMERODEPALLET = p.NUMERO
  JOIN TR_DETALLE_DE_PALLET_NEW d
    ON d.PALLET_ID = p.NUMERO
  JOIN mdiv z
    ON z.CREFEREN = d.PLU
  WHERE v.FECHAYHORADEINICIO >= TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS')
    AND v.FECHAYHORADEINICIO <  TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS')
)
SELECT
  ALMACEN,
  COUNT(DISTINCT CODIGODEVIAJE) AS VIAJES_PLANIFICADOS,
  COUNT(DISTINCT CASE WHEN TIPO = 'PICKING' THEN PALLET_ID END) AS PALLETS_PICKING_PLANIFICADOS,
  SUM(CASE WHEN TIPO = 'PICKING' THEN CANTIDAD ELSE 0 END) AS BULTOS_PICKING_PLANIFICADOS,
  COUNT(DISTINCT CASE WHEN TIPO = 'SURTIDO PALLET COMPLETO' THEN PALLET_ID END) AS PALLETS_SPC_PLANIFICADOS,
  SUM(CASE WHEN TIPO = 'SURTIDO PALLET COMPLETO' THEN CANTIDAD ELSE 0 END) AS BULTOS_SPC_PLANIFICADOS
FROM base
WHERE ALMACEN IN ('SECOS', 'REFRIGERADOS', 'NOA')
GROUP BY ALMACEN
"""


QUERY_DAILY_PICKING_PLAN = QUERY_DAILY_PLANIFICACION
QUERY_DAILY_DESPACHO_PLAN = QUERY_DAILY_PLANIFICACION
QUERY_DAILY_SPC_PLAN = QUERY_DAILY_PLANIFICACION


def query_productive_db_daily_planificacion(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_DAILY_PLANIFICACION,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


def query_productive_db_daily_picking_plan(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    rows = query_productive_db_daily_planificacion(fecha_desde, fecha_hasta)
    return [
        {
            **row,
            "BULTOS_PLANIFICADOS": row.get("BULTOS_PICKING_PLANIFICADOS", row.get("bultos_picking_planificados", 0)),
            "PALLETS_PICKING_PLANIFICADOS": row.get("PALLETS_PICKING_PLANIFICADOS", row.get("pallets_picking_planificados", 0)),
        }
        for row in rows
    ]


def query_productive_db_daily_despacho_plan(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return query_productive_db_daily_planificacion(fecha_desde, fecha_hasta)


def query_productive_db_daily_spc_plan(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    rows = query_productive_db_daily_planificacion(fecha_desde, fecha_hasta)
    return [
        {
            **row,
            "PALLETS_TOTALES_PLANIFICADOS": row.get("PALLETS_SPC_PLANIFICADOS", row.get("pallets_spc_planificados", 0)),
        }
        for row in rows
    ]


QUERY_DAILY_CLARK_REAL_OLD = """
WITH prm AS (
  SELECT
    TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS') AS p_from,
    TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS') AS p_to,
    15 AS tol_min
  FROM dual
),
mdiv AS (
  SELECT
    s.CREFEREN,
    d.CDIVISIO
  FROM f602asec s
  JOIN F601SECT d
    ON d.CNSECTOR = s.CNSECTOR
),
leg AS (
  SELECT DISTINCT h.COPECREA
  FROM f132hist h
  WHERE h.FCREAREG >= (SELECT p_from FROM prm)
    AND h.FCREAREG <  (SELECT p_to FROM prm)
    AND h.CDESCRIP IN (
      'GUARADO PALETS ENTRADA',
      'EXTRACCION DE REAPROS',
      'EXTRACCION TRASPASOS',
      'SURTIDO P.COMPLETOS'
    )
),
bas AS (
  SELECT
    h.COPECREA,
    h.FCREAREG,
    h.CDESCRIP,
    h.QCANTIDA,
    h.QPESOREG,
    h.CZONAORI,
    h.CUBIORIG,
    h.CNUPALET,
    h.CREFEREN,
    pv.TURNO AS tur_pv
  FROM f132hist h
  JOIN leg l
    ON l.COPECREA = h.COPECREA
  LEFT JOIN PV_DIA_LABORAL pv
    ON TO_CHAR(pv.LEGAJO) = TO_CHAR(h.COPECREA)
   AND pv.FECHA = TO_NUMBER(TO_CHAR(h.FCREAREG,'YYYYMMDD'))
  WHERE h.FCREAREG >= (SELECT p_from FROM prm)
    AND h.FCREAREG <  (SELECT p_to FROM prm)
),
enr AS (
  SELECT
    b.COPECREA,
    b.FCREAREG,
    b.CDESCRIP,
    b.QCANTIDA,
    b.QPESOREG,
    b.CZONAORI,
    b.CUBIORIG,
    b.CNUPALET,
    b.CREFEREN,
    b.tur_pv,
    CASE
      WHEN TO_CHAR(b.FCREAREG,'HH24MISS') >= '060000'
       AND TO_CHAR(b.FCREAREG,'HH24MISS') <  '140000' THEN 'TM'
      WHEN TO_CHAR(b.FCREAREG,'HH24MISS') >= '140000'
       AND TO_CHAR(b.FCREAREG,'HH24MISS') <  '220000' THEN 'TT'
      ELSE 'TN'
    END AS tur_real,
    CASE
      WHEN TO_CHAR(b.FCREAREG,'HH24MISS') >= TO_CHAR(TO_DATE('06:00:00','HH24:MI:SS') - NUMTODSINTERVAL((SELECT tol_min FROM prm),'MINUTE'),'HH24MISS')
       AND TO_CHAR(b.FCREAREG,'HH24MISS') <  '060000'
       AND b.tur_pv = 1 THEN 'TM'
      WHEN TO_CHAR(b.FCREAREG,'HH24MISS') >= TO_CHAR(TO_DATE('14:00:00','HH24:MI:SS') - NUMTODSINTERVAL((SELECT tol_min FROM prm),'MINUTE'),'HH24MISS')
       AND TO_CHAR(b.FCREAREG,'HH24MISS') <  '140000'
       AND b.tur_pv = 2 THEN 'TT'
      WHEN TO_CHAR(b.FCREAREG,'HH24MISS') >= TO_CHAR(TO_DATE('22:00:00','HH24:MI:SS') - NUMTODSINTERVAL((SELECT tol_min FROM prm),'MINUTE'),'HH24MISS')
       AND TO_CHAR(b.FCREAREG,'HH24MISS') <  '220000'
       AND b.tur_pv = 3 THEN 'TN'
      ELSE
        CASE
          WHEN TO_CHAR(b.FCREAREG,'HH24MISS') >= '060000'
           AND TO_CHAR(b.FCREAREG,'HH24MISS') <  '140000' THEN 'TM'
          WHEN TO_CHAR(b.FCREAREG,'HH24MISS') >= '140000'
           AND TO_CHAR(b.FCREAREG,'HH24MISS') <  '220000' THEN 'TT'
          ELSE 'TN'
        END
    END AS turno,
    m.CDIVISIO AS division
  FROM bas b
  LEFT JOIN mdiv m
    ON m.CREFEREN = b.CREFEREN
),
enr2 AS (
  SELECT
    e.*,
    CASE
      WHEN e.turno = 'TM'
       AND TO_CHAR(e.FCREAREG,'HH24MISS') < '060000'
      THEN TRUNC(e.FCREAREG)
      ELSE TRUNC(e.FCREAREG - INTERVAL '6' HOUR)
    END AS dia_op
  FROM enr e
),
ven AS (
  SELECT
    e.COPECREA,
    e.FCREAREG,
    e.CDESCRIP,
    e.QCANTIDA,
    e.QPESOREG,
    e.CZONAORI,
    e.CUBIORIG,
    e.CNUPALET,
    e.CREFEREN,
    e.turno,
    e.dia_op,
    e.division
  FROM enr2 e
  WHERE e.FCREAREG >= (SELECT p_from FROM prm)
    AND e.FCREAREG <  (SELECT p_to FROM prm)
),
mapv AS (
  SELECT
    v.*,
    CASE
      WHEN TO_CHAR(v.dia_op, 'DY', 'NLS_DATE_LANGUAGE=ENGLISH') IN ('FRI','SAT','SUN')
      THEN TRUNC(NEXT_DAY(v.dia_op, 'LUNES'))
      ELSE v.dia_op + 1
    END AS dia_daily
  FROM ven v
),
seq AS (
  SELECT
    m.*,
    LAG(m.FCREAREG) OVER (
      PARTITION BY m.COPECREA, m.dia_op, m.turno
      ORDER BY m.FCREAREG, m.CDESCRIP, m.CNUPALET, m.CREFEREN
    ) AS f_prev_turno
  FROM mapv m
),
dur AS (
  SELECT
    s.*,
    CASE
      WHEN s.f_prev_turno IS NULL THEN 0
      ELSE (s.FCREAREG - s.f_prev_turno) * 86400
    END AS dur_s_turno
  FROM seq s
),
clk AS (
  SELECT
    d.COPECREA,
    d.FCREAREG,
    d.CDESCRIP,
    d.CNUPALET,
    d.turno,
    d.dia_op,
    d.dia_daily,
    d.division,
    d.dur_s_turno
  FROM dur d
  WHERE d.CDESCRIP IN (
    'GUARADO PALETS ENTRADA',
    'EXTRACCION DE REAPROS',
    'EXTRACCION TRASPASOS',
    'SURTIDO P.COMPLETOS'
  )
),
agt AS (
  SELECT
    m.dia_op,
    m.dia_daily,
    m.turno,
    m.COPECREA,
    m.division,
    COUNT(m.CNUPALET) AS pallets_totales,
    COUNT(DISTINCT m.CNUPALET) AS pallets_distintos,
    SUM(m.dur_s_turno) / 3600 AS hs_clark_total
  FROM clk m
  GROUP BY
    m.dia_op,
    m.dia_daily,
    m.turno,
    m.COPECREA,
    m.division
)
SELECT
  CASE division
    WHEN 1 THEN 'SECOS'
    WHEN 2 THEN 'REFRIGERADOS'
    WHEN 4 THEN 'REFRIGERADOS'
    WHEN 6 THEN 'NOA'
  END AS ALMACEN,
  COUNT(DISTINCT COPECREA) AS LEGAJOS,
  SUM(pallets_totales) AS PALLETS,
  SUM(pallets_distintos) AS PALLETS_DISTINTOS,
  ROUND(SUM(pallets_totales) / COUNT(DISTINCT COPECREA), 2) AS PRODUCCION
FROM agt
WHERE division IN (1, 2, 4, 6)
GROUP BY CASE division
  WHEN 1 THEN 'SECOS'
  WHEN 2 THEN 'REFRIGERADOS'
  WHEN 4 THEN 'REFRIGERADOS'
  WHEN 6 THEN 'NOA'
END
"""


QUERY_DAILY_CLARK_DETAIL = """
WITH mdiv AS (
  SELECT
    s.CREFEREN,
    CASE d.CDIVISIO
      WHEN 1 THEN 'SECOS'
      WHEN 2 THEN 'REFRIGERADOS'
      WHEN 4 THEN 'REFRIGERADOS'
      WHEN 6 THEN 'NOA'
      ELSE 'OTROS'
    END AS ALMACEN
  FROM f602asec s
  JOIN F601SECT d
    ON d.CNSECTOR = s.CNSECTOR
)
SELECT
  (
    SELECT b.ALMACEN
    FROM mdiv b
    WHERE h.CREFEREN = b.CREFEREN
      AND ROWNUM = 1
  ) AS ALMACEN,
  h.COPECREA AS LEGAJO,
  l.nombre AS NOMBRE,
  h.FCREAREG,
  h.CNUPALET AS PALLET,
  h.CDESCRIP AS OPERACION
FROM f132hist h
LEFT JOIN PV_LEGAJO l
  ON h.COPECREA = l.legajo
WHERE h.FCREAREG >= TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS')
  AND h.FCREAREG <  TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS')
  AND h.CDESCRIP IN (
    'GUARADO PALETS ENTRADA',
    'EXTRACCION DE REAPROS',
    'EXTRACCION TRASPASOS',
    'SURTIDO P.COMPLETOS'
  )
  AND h.CNUPALET > 0
  AND (
    SELECT b.ALMACEN
    FROM mdiv b
    WHERE h.CREFEREN = b.CREFEREN
      AND ROWNUM = 1
  ) IN ('SECOS', 'REFRIGERADOS', 'NOA')
ORDER BY ALMACEN, h.COPECREA, h.FCREAREG, h.CNUPALET
"""


QUERY_DAILY_CLARK_REAL = """
WITH prm AS (
  SELECT
    TO_DATE(:fecha_desde, 'YYYY-MM-DD HH24:MI:SS') AS p_from,
    TO_DATE(:fecha_hasta, 'YYYY-MM-DD HH24:MI:SS') AS p_to,
    15 AS tol_min
  FROM dual
),
mdiv AS (
  SELECT
    s.CREFEREN,
    d.CDIVISIO
  FROM f602asec s
  JOIN F601SECT d
    ON d.CNSECTOR = s.CNSECTOR
),
leg AS (
  SELECT DISTINCT h.COPECREA
  FROM f132hist h
  WHERE h.FCREAREG >= (SELECT p_from FROM prm)
    AND h.FCREAREG <  (SELECT p_to FROM prm)
    AND h.CDESCRIP IN (
      'GUARADO PALETS ENTRADA',
      'EXTRACCION DE REAPROS',
      'EXTRACCION TRASPASOS',
      'SURTIDO P.COMPLETOS'
    )
),
bas AS (
  SELECT
    h.COPECREA,
    h.FCREAREG,
    h.CDESCRIP,
    h.CNUPALET,
    h.CREFEREN,
    pv.TURNO AS tur_pv
  FROM f132hist h
  JOIN leg l
    ON l.COPECREA = h.COPECREA
  LEFT JOIN PV_DIA_LABORAL pv
    ON TO_CHAR(pv.LEGAJO) = TO_CHAR(h.COPECREA)
   AND pv.FECHA = TO_NUMBER(TO_CHAR(h.FCREAREG,'YYYYMMDD'))
  WHERE h.FCREAREG >= (SELECT p_from FROM prm)
    AND h.FCREAREG <  (SELECT p_to FROM prm)
),
enr AS (
  SELECT
    b.COPECREA,
    b.FCREAREG,
    b.CDESCRIP,
    b.CNUPALET,
    b.CREFEREN,
    CASE
      WHEN TO_CHAR(b.FCREAREG,'HH24MISS') >= TO_CHAR(TO_DATE('06:00:00','HH24:MI:SS') - NUMTODSINTERVAL((SELECT tol_min FROM prm),'MINUTE'),'HH24MISS')
       AND TO_CHAR(b.FCREAREG,'HH24MISS') <  '060000'
       AND b.tur_pv = 1 THEN 'TM'
      WHEN TO_CHAR(b.FCREAREG,'HH24MISS') >= TO_CHAR(TO_DATE('14:00:00','HH24:MI:SS') - NUMTODSINTERVAL((SELECT tol_min FROM prm),'MINUTE'),'HH24MISS')
       AND TO_CHAR(b.FCREAREG,'HH24MISS') <  '140000'
       AND b.tur_pv = 2 THEN 'TT'
      WHEN TO_CHAR(b.FCREAREG,'HH24MISS') >= TO_CHAR(TO_DATE('22:00:00','HH24:MI:SS') - NUMTODSINTERVAL((SELECT tol_min FROM prm),'MINUTE'),'HH24MISS')
       AND TO_CHAR(b.FCREAREG,'HH24MISS') <  '220000'
       AND b.tur_pv = 3 THEN 'TN'
      WHEN TO_CHAR(b.FCREAREG,'HH24MISS') >= '060000'
       AND TO_CHAR(b.FCREAREG,'HH24MISS') <  '140000' THEN 'TM'
      WHEN TO_CHAR(b.FCREAREG,'HH24MISS') >= '140000'
       AND TO_CHAR(b.FCREAREG,'HH24MISS') <  '220000' THEN 'TT'
      ELSE 'TN'
    END AS turno,
    m.CDIVISIO AS division
  FROM bas b
  LEFT JOIN mdiv m
    ON m.CREFEREN = b.CREFEREN
),
ven AS (
  SELECT
    e.*,
    CASE
      WHEN e.turno = 'TM'
       AND TO_CHAR(e.FCREAREG,'HH24MISS') < '060000'
      THEN TRUNC(e.FCREAREG)
      ELSE TRUNC(e.FCREAREG - INTERVAL '6' HOUR)
    END AS dia_op
  FROM enr e
  WHERE e.FCREAREG >= (SELECT p_from FROM prm)
    AND e.FCREAREG <  (SELECT p_to FROM prm)
),
seq AS (
  SELECT
    v.*,
    LAG(v.FCREAREG) OVER (
      PARTITION BY v.COPECREA,
        CASE
          WHEN v.turno = 'TM' AND TO_CHAR(v.FCREAREG,'HH24MISS') < '060000' THEN TRUNC(v.FCREAREG)
          ELSE TRUNC(v.FCREAREG - INTERVAL '6' HOUR)
        END,
        v.turno
      ORDER BY v.FCREAREG, v.CDESCRIP, v.CNUPALET, v.CREFEREN
    ) AS f_prev_turno
  FROM ven v
),
dur AS (
  SELECT
    s.*,
    CASE
      WHEN s.f_prev_turno IS NULL THEN 0
      ELSE (s.FCREAREG - s.f_prev_turno) * 86400
    END AS dur_s_turno
  FROM seq s
),
clk AS (
  SELECT *
  FROM dur
  WHERE CDESCRIP IN (
    'GUARADO PALETS ENTRADA',
    'EXTRACCION DE REAPROS',
    'EXTRACCION TRASPASOS',
    'SURTIDO P.COMPLETOS'
  )
),
agt AS (
  SELECT
    m.COPECREA,
    m.turno,
    m.division,
    COUNT(m.CNUPALET) AS pallets_totales,
    SUM(m.dur_s_turno) / 3600 AS hs_clark_total,
    COUNT(CASE WHEN m.CDESCRIP = 'SURTIDO P.COMPLETOS' THEN m.CNUPALET END) AS pallets_tot_surtido
  FROM clk m
  GROUP BY
    m.COPECREA,
    m.turno,
    m.division
)
SELECT
  CASE
    WHEN t.division = 1 THEN 'SECOS'
    WHEN t.division = 2 THEN 'REFRIGERADOS'
    WHEN t.division = 4 THEN 'REFRIGERADOS'
    WHEN t.division = 6 THEN 'NOA'
  END AS ALMACEN,
  t.COPECREA,
  t.turno,
  t.pallets_totales,
  t.hs_clark_total,
  t.pallets_tot_surtido
FROM agt t
WHERE t.division IN (1, 2, 4, 6)
ORDER BY
  ALMACEN,
  t.COPECREA,
  t.turno
"""


def query_productive_db_daily_clark_real(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_DAILY_CLARK_REAL,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


def query_productive_db_daily_clark_detail(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    raise RuntimeError("Detalle Clark deshabilitado: usar daily_clark_real agregado.")


def query_productive_db_historia_productividad_legajo(fecha_desde: str, fecha_hasta: str, legajo: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_HISTORIA_PRODUCTIVIDAD_LEGAJO,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
        legajo=legajo,
    )


def query_productive_db_historia_productividad_bulk(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_HISTORIA_PRODUCTIVIDAD_BULK,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


def query_productive_db_historia_tnc_legajo(fecha_desde: str, fecha_hasta: str, legajo: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_HISTORIA_TNC_LEGAJO,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
        legajo=legajo,
    )


def query_productive_db_historia_actividad_operaciones(fecha_desde: str, fecha_hasta: str, legajo: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_HISTORIA_ACTIVIDAD_OPERACIONES,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
        legajo=legajo,
    )


def query_productive_db_historia_actividad_operaciones_bulk(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_HISTORIA_ACTIVIDAD_OPERACIONES_BULK,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


def query_productive_db_plantel_legajo_actividades(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_PLANTEL_LEGAJO_ACTIVIDADES,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


def query_productive_db_online_detail(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_PRODUCTIVIDAD_ONLINE_DETAIL,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


def query_productive_db_gestion_productividad_picking(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_GESTION_PRODUCTIVIDAD_PICKING,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


def query_productive_db_picking_tiempos_muertos(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_PICKING_TIEMPOS_MUERTOS_DETAIL,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


def query_productive_db_picking_tnc(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_PICKING_TNC_DETAIL,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


def query_productive_db_tnc_monitor(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_TNC_MONITOR,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


def query_productive_db_tnc_master() -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_TNC_MASTER,
        fecha_desde="",
        fecha_hasta="",
    )


def _empty_tnc_metric(label: str = "") -> dict[str, Any]:
    return {
        "label": label,
        "codigo_tnc": "",
        "eventos": 0,
        "minutos_total": 0,
        "minutos_promedio": 0,
        "exceso_total": 0,
        "excedidos": 0,
        "activos": 0,
    }


def _build_tnc_indicators(raw_rows: list[dict[str, Any]], fecha_desde: str, fecha_hasta: str) -> dict[str, Any]:
    by_tnc: dict[str, dict[str, Any]] = {}
    by_day: dict[str, dict[str, Any]] = {}
    by_area: dict[str, dict[str, Any]] = {}
    by_puesto: dict[str, dict[str, Any]] = {}
    by_operator: dict[str, dict[str, Any]] = {}
    by_estado_tiempo: dict[str, dict[str, Any]] = {}

    total_minutos = 0
    total_exceso = 0
    total_eventos = 0
    activos = 0
    excedidos = 0

    for row in raw_rows:
        tnc = _safe_str(row.get("TNC"), "Sin descripcion") or "Sin descripcion"
        codigo = _safe_str(row.get("CODIGO_TNC"), "")
        dia = _safe_str(row.get("DIA_TNC"), "") or "Sin fecha"
        area = _safe_str(row.get("AREA"), "Sin area") or "Sin area"
        puesto = _safe_str(row.get("PUESTO"), "Sin puesto") or "Sin puesto"
        legajo = _safe_str(row.get("LEGAJO"), "")
        operario = _safe_str(row.get("OPERARIO"), "") or legajo or "Sin operario"
        estado = _safe_str(row.get("ESTADO"), "")
        estado_tiempo = _safe_str(row.get("ESTADO_TIEMPO"), "Dentro de tope") or "Dentro de tope"
        minutos = int(_safe_float(row.get("MINUTOS")))
        tope = int(_safe_float(row.get("TOPE")))
        exceso = max(minutos - tope, 0) if tope > 0 else 0
        is_activo = estado == "Activo"
        is_excedido = exceso > 0

        total_eventos += 1
        total_minutos += minutos
        total_exceso += exceso
        activos += 1 if is_activo else 0
        excedidos += 1 if is_excedido else 0

        tnc_key = codigo or tnc
        tnc_metric = by_tnc.setdefault(tnc_key, _empty_tnc_metric(tnc))
        tnc_metric["codigo_tnc"] = codigo

        for metric in (
            tnc_metric,
            by_day.setdefault(dia, _empty_tnc_metric(dia)),
            by_area.setdefault(area, _empty_tnc_metric(area)),
            by_puesto.setdefault(puesto, _empty_tnc_metric(puesto)),
            by_operator.setdefault(f"{legajo}|{operario}", _empty_tnc_metric(operario)),
            by_estado_tiempo.setdefault(estado_tiempo, _empty_tnc_metric(estado_tiempo)),
        ):
            metric["eventos"] += 1
            metric["minutos_total"] += minutos
            metric["exceso_total"] += exceso
            metric["excedidos"] += 1 if is_excedido else 0
            metric["activos"] += 1 if is_activo else 0

    def finalize(metric: dict[str, Any]) -> dict[str, Any]:
        eventos = int(metric.get("eventos") or 0)
        minutos = int(metric.get("minutos_total") or 0)
        metric["minutos_promedio"] = round(minutos / eventos, 1) if eventos else 0
        metric["participacion_minutos"] = round((minutos / total_minutos) * 100, 1) if total_minutos else 0
        metric["tasa_exceso"] = round((int(metric.get("excedidos") or 0) / eventos) * 100, 1) if eventos else 0
        return metric

    by_tnc_rows = [finalize(item) for item in by_tnc.values()]
    by_day_rows = [finalize(item) for item in by_day.values()]
    by_area_rows = [finalize(item) for item in by_area.values()]
    by_puesto_rows = [finalize(item) for item in by_puesto.values()]
    by_operator_rows = [finalize(item) for item in by_operator.values()]
    by_estado_rows = [finalize(item) for item in by_estado_tiempo.values()]

    by_tnc_rows.sort(key=lambda item: item["minutos_total"], reverse=True)
    by_day_rows.sort(key=lambda item: item["label"])
    by_area_rows.sort(key=lambda item: item["minutos_total"], reverse=True)
    by_puesto_rows.sort(key=lambda item: item["minutos_total"], reverse=True)
    by_operator_rows.sort(key=lambda item: item["minutos_total"], reverse=True)
    by_estado_rows.sort(key=lambda item: item["minutos_total"], reverse=True)

    return {
        "fecha_desde": fecha_desde,
        "fecha_hasta": fecha_hasta,
        "rows": [
            {
                "fecha": _safe_str(row.get("DIA_TNC"), ""),
                "turno_key": _safe_str(row.get("TURNO_KEY"), ""),
                "turno_label": _safe_str(row.get("TURNO_LABEL"), ""),
                "legajo": _safe_str(row.get("LEGAJO"), ""),
                "operario": _safe_str(row.get("OPERARIO"), ""),
                "area": _safe_str(row.get("AREA"), ""),
                "puesto": _safe_str(row.get("PUESTO"), ""),
                "codigo_tnc": _safe_str(row.get("CODIGO_TNC"), ""),
                "tnc": _safe_str(row.get("TNC"), ""),
                "estado": _safe_str(row.get("ESTADO"), ""),
                "estado_tiempo": _safe_str(row.get("ESTADO_TIEMPO"), ""),
                "minutos": int(_safe_float(row.get("MINUTOS"))),
                "tope": int(_safe_float(row.get("TOPE"))),
                "diferencia": int(_safe_float(row.get("DIFERENCIA"))),
            }
            for row in raw_rows
        ],
        "summary": {
            "eventos": total_eventos,
            "minutos_total": total_minutos,
            "horas_total": round(total_minutos / 60, 1),
            "minutos_promedio": round(total_minutos / total_eventos, 1) if total_eventos else 0,
            "tnc_distintos": len(by_tnc_rows),
            "activos": activos,
            "excedidos": excedidos,
            "exceso_total": total_exceso,
            "tasa_exceso": round((excedidos / total_eventos) * 100, 1) if total_eventos else 0,
            "dias": len(by_day_rows),
            "source_name": "oracle_productiva",
        },
        "by_tnc": by_tnc_rows[:20],
        "by_day": by_day_rows,
        "by_area": by_area_rows[:12],
        "by_puesto": by_puesto_rows[:12],
        "by_operator": by_operator_rows[:12],
        "by_estado_tiempo": by_estado_rows,
    }


TNC_CACHE_TODAY_TTL_MINUTES = 10


def _tnc_turn_for_timestamp(value: str) -> tuple[str, str]:
    try:
        dt = datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S")
        hour = dt.hour
    except ValueError:
        return "sin_turno", "Sin turno"
    if 6 <= hour < 14:
        return "manana", "Manana"
    if 14 <= hour < 22:
        return "tarde", "Tarde"
    return "noche", "Noche"


def _iter_dates_inclusive(fecha_desde: str, fecha_hasta: str) -> list[str]:
    start = datetime.strptime(fecha_desde, "%Y-%m-%d").date()
    end = datetime.strptime(fecha_hasta, "%Y-%m-%d").date()
    days = []
    current = start
    while current <= end:
        days.append(current.isoformat())
        current += timedelta(days=1)
    return days


def _tnc_cache_row_from_oracle(row: dict[str, Any], synced_at: str) -> dict[str, Any]:
    dia = _safe_str(row.get("DIA_TNC"), "")
    inicio = _safe_str(row.get("INICIO"), "")
    lote_ts = _safe_str(row.get("LOTEINFORMACION_TS"), "") or (f"{dia} {inicio}" if dia and inicio else "")
    ultima_ts = _safe_str(row.get("ULTIMAMODIFICACION_TS"), "")
    turno_key, turno_label = _tnc_turn_for_timestamp(lote_ts)
    empresa = _safe_str(row.get("EMPRESA"), "")
    almacen = _safe_str(row.get("ALMACEN"), "")
    legajo = _safe_str(row.get("LEGAJO"), "")
    codigo = _safe_str(row.get("CODIGO_TNC"), "")
    uid_seed = "|".join([empresa, almacen, legajo, codigo, lote_ts])
    minutos = int(_safe_float(row.get("MINUTOS")))
    tope = int(_safe_float(row.get("TOPE")))
    diferencia = int(_safe_float(row.get("DIFERENCIA")))
    estado_tiempo = _safe_str(row.get("ESTADO_TIEMPO"), "")
    if tope > 0 and minutos > tope:
        estado_tiempo = "Excedido"
    elif not estado_tiempo:
        estado_tiempo = "Dentro de tope"
    return {
        "row_uid": hashlib.sha1(uid_seed.encode("utf-8")).hexdigest(),
        "empresa": empresa,
        "almacen": almacen,
        "legajo": legajo,
        "operario": _safe_str(row.get("OPERARIO"), ""),
        "area": _safe_str(row.get("AREA"), ""),
        "puesto": _safe_str(row.get("PUESTO"), ""),
        "foto": _safe_str(row.get("FOTO"), ""),
        "codigo_tnc": codigo,
        "descripcion_tnc": _safe_str(row.get("TNC"), ""),
        "dia_tnc": dia or lote_ts[:10],
        "turno_key": turno_key,
        "turno_label": turno_label,
        "loteinformacion": lote_ts,
        "ultimamodificacion": ultima_ts,
        "inicio": inicio,
        "fin": _safe_str(row.get("FIN"), ""),
        "estado": _safe_str(row.get("ESTADO"), ""),
        "minutos": minutos,
        "tope": tope,
        "diferencia": diferencia,
        "estado_tiempo": estado_tiempo,
        "synced_at": synced_at,
    }


async def _tnc_cache_day_is_fresh(db: aiosqlite.Connection, day: str, *, force_refresh: bool) -> bool:
    if force_refresh:
        return False
    async with db.execute(
        "SELECT synced_at, estado FROM tnc_cache_sync WHERE dia_tnc = ?",
        (day,),
    ) as cur:
        row = await cur.fetchone()
    if not row or row["estado"] != "complete":
        return False
    today = datetime.now().date().isoformat()
    if day != today:
        return True
    try:
        synced_at = datetime.strptime(str(row["synced_at"])[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return False
    return datetime.now() - synced_at <= timedelta(minutes=TNC_CACHE_TODAY_TTL_MINUTES)


async def _save_tnc_cache_day(day: str, raw_rows: list[dict[str, Any]]) -> int:
    synced_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cache_rows = [_tnc_cache_row_from_oracle(row, synced_at) for row in raw_rows]
    async with aiosqlite.connect(DB_PATH, timeout=SQLITE_BUSY_TIMEOUT_SECONDS) as db:
        await db.execute("DELETE FROM tnc_eventos_cache WHERE dia_tnc = ?", (day,))
        await db.executemany(
            """
            INSERT OR REPLACE INTO tnc_eventos_cache (
                row_uid, empresa, almacen, legajo, operario, area, puesto, foto,
                codigo_tnc, descripcion_tnc, dia_tnc, turno_key, turno_label,
                loteinformacion, ultimamodificacion, inicio, fin, estado,
                minutos, tope, diferencia, estado_tiempo, synced_at
            ) VALUES (
                :row_uid, :empresa, :almacen, :legajo, :operario, :area, :puesto, :foto,
                :codigo_tnc, :descripcion_tnc, :dia_tnc, :turno_key, :turno_label,
                :loteinformacion, :ultimamodificacion, :inicio, :fin, :estado,
                :minutos, :tope, :diferencia, :estado_tiempo, :synced_at
            )
            """,
            cache_rows,
        )
        await db.execute(
            """
            INSERT INTO tnc_cache_sync (dia_tnc, synced_at, registros, estado, error)
            VALUES (?, ?, ?, 'complete', NULL)
            ON CONFLICT(dia_tnc) DO UPDATE SET
                synced_at = excluded.synced_at,
                registros = excluded.registros,
                estado = 'complete',
                error = NULL
            """,
            (day, synced_at, len(cache_rows)),
        )
        await db.commit()
    return len(cache_rows)


async def _mark_tnc_cache_day_error(day: str, exc: Exception) -> None:
    async with aiosqlite.connect(DB_PATH, timeout=SQLITE_BUSY_TIMEOUT_SECONDS) as db:
        await db.execute(
            """
            INSERT INTO tnc_cache_sync (dia_tnc, synced_at, registros, estado, error)
            VALUES (?, CURRENT_TIMESTAMP, 0, 'error', ?)
            ON CONFLICT(dia_tnc) DO UPDATE SET
                synced_at = CURRENT_TIMESTAMP,
                estado = 'error',
                error = excluded.error
            """,
            (day, str(exc)[:500]),
        )
        await db.commit()


async def ensure_tnc_cache_range(
    fecha_desde: str,
    fecha_hasta: str,
    *,
    force_refresh: bool = False,
    stop_on_error: bool = True,
    max_refresh_days: int | None = None,
) -> dict[str, Any]:
    days = _iter_dates_inclusive(fecha_desde, fecha_hasta)
    refreshed = []
    cached = []
    errors = []
    async with aiosqlite.connect(DB_PATH, timeout=SQLITE_BUSY_TIMEOUT_SECONDS) as db:
        db.row_factory = aiosqlite.Row
        freshness = {
            day: await _tnc_cache_day_is_fresh(db, day, force_refresh=force_refresh)
            for day in days
        }
    days_to_refresh = [day for day in days if not freshness[day]]
    if max_refresh_days is not None and len(days_to_refresh) > max_refresh_days:
        raise RuntimeError(
            f"El rango requiere sincronizar {len(days_to_refresh)} dias desde Oracle. "
            f"Usa la precarga controlada o reduce el rango a {max_refresh_days} dias sin cache."
        )
    for day in days:
        if freshness[day]:
            cached.append(day)
            continue
        query_desde = f"{day} 00:00:00"
        query_hasta = (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d 00:00:00")
        try:
            raw_rows = await asyncio.to_thread(query_productive_db_tnc_monitor, query_desde, query_hasta)
            count = await _save_tnc_cache_day(day, raw_rows)
            refreshed.append({"dia": day, "registros": count})
        except Exception as exc:
            await _mark_tnc_cache_day_error(day, exc)
            errors.append({"dia": day, "error": str(exc)})
            if stop_on_error:
                raise
    return {
        "days_total": len(days),
        "days_cached": len(cached),
        "days_refreshed": len(refreshed),
        "cached": cached,
        "refreshed": refreshed,
        "errors": errors,
    }


async def _load_tnc_cache_rows(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT
                empresa AS EMPRESA,
                almacen AS ALMACEN,
                legajo AS LEGAJO,
                operario AS OPERARIO,
                area AS AREA,
                puesto AS PUESTO,
                foto AS FOTO,
                codigo_tnc AS CODIGO_TNC,
                descripcion_tnc AS TNC,
                dia_tnc AS DIA_TNC,
                loteinformacion AS LOTEINFORMACION_TS,
                ultimamodificacion AS ULTIMAMODIFICACION_TS,
                inicio AS INICIO,
                fin AS FIN,
                estado AS ESTADO,
                minutos AS MINUTOS,
                tope AS TOPE,
                diferencia AS DIFERENCIA,
                estado_tiempo AS ESTADO_TIEMPO,
                turno_key AS TURNO_KEY,
                turno_label AS TURNO_LABEL
            FROM tnc_eventos_cache
            WHERE dia_tnc >= ? AND dia_tnc <= ?
            ORDER BY loteinformacion DESC
            """,
            (fecha_desde, fecha_hasta),
        ) as cur:
            return [dict(row) for row in await cur.fetchall()]


def query_productive_db_picking_analysis_detail(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_PICKING_ANALISIS_DETAIL,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


def query_productive_db_picking_ubicaciones_hist(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    return _query_productive_db_sql(
        QUERY_PICKING_UBICACIONES_HIST,
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )


def _ensure_java_helper_compiled() -> None:
    javac_bin = os.getenv(
        "PRODUCTIVE_DB_JAVAC_BIN",
        r"C:\Program Files\Android\openjdk\jdk-21.0.8\bin\javac.exe",
    ).strip()
    if not Path(javac_bin).exists():
        raise RuntimeError(
            f"No se encontró javac para el fallback JDBC. Ruta configurada: {javac_bin}"
        )

    JAVA_BUILD_DIR.mkdir(parents=True, exist_ok=True)
    class_file = JAVA_BUILD_DIR / "OracleProductividadQuery.class"
    if class_file.exists() and class_file.stat().st_mtime >= JAVA_HELPER_SRC.stat().st_mtime:
        return

    result = subprocess.run(
        [javac_bin, "-d", str(JAVA_BUILD_DIR), str(JAVA_HELPER_SRC)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "No se pudo compilar el helper JDBC de Oracle. "
            f"STDERR: {result.stderr.strip() or result.stdout.strip()}"
        )


def _query_productive_db_via_jdbc(query: str, fecha_desde: str, fecha_hasta: str, legajo: str | None = None, *, raw_sql: bool = False, timeout_seconds: int | None = None) -> list[dict[str, Any]]:
    user = os.getenv("PRODUCTIVE_DB_USER", "").strip()
    password = os.getenv("PRODUCTIVE_DB_PASSWORD", "").strip()
    host = os.getenv("PRODUCTIVE_DB_HOST", "").strip()
    port = os.getenv("PRODUCTIVE_DB_PORT", "1521").strip()
    service_name = os.getenv("PRODUCTIVE_DB_SERVICE_NAME", "").strip()
    java_bin = os.getenv(
        "PRODUCTIVE_DB_JAVA_BIN",
        r"C:\Users\207189\AppData\Local\DBeaver\jre\bin\java.exe",
    ).strip()
    ojdbc_jar = os.getenv(
        "PRODUCTIVE_DB_OJDBC_JAR",
        r"C:\Users\207189\AppData\Roaming\DBeaverData\drivers\maven\maven-central\com.oracle.database.jdbc\ojdbc11-23.2.0.0.jar",
    ).strip()

    if not all([user, host, service_name]):
        raise RuntimeError(
            "Faltan variables de conexion JDBC a BD productiva: "
            "PRODUCTIVE_DB_USER, PRODUCTIVE_DB_HOST, PRODUCTIVE_DB_SERVICE_NAME."
        )
    if not password:
        raise RuntimeError("Falta completar PRODUCTIVE_DB_PASSWORD en .env.")
    if not Path(java_bin).exists():
        raise RuntimeError(f"No se encontró Java para fallback JDBC: {java_bin}")
    if not Path(ojdbc_jar).exists():
        raise RuntimeError(f"No se encontró el driver JDBC Oracle: {ojdbc_jar}")

    _ensure_java_helper_compiled()
    jdbc_url = f"jdbc:oracle:thin:@//{host}:{port}/{service_name}"
    classpath = os.pathsep.join([str(JAVA_BUILD_DIR), ojdbc_jar])
    normalized_query = " ".join(query.upper().split())
    if raw_sql:
        query_key = "raw_sql_env"
    elif (
        "F810VIAJ" in normalized_query
        and "F080CPSA" in normalized_query
        and "BULTOS_CALCULADOS" in normalized_query
        and "VOLUMEN_CALCULADO" in normalized_query
        and "CSITVIAJ = 'EP'" in normalized_query
    ):
        query_key = "monitor_cargas"
    elif (
        "F956MTNC" in normalized_query
        and "CODIGO_TNC" in normalized_query
        and "F957ATNC" not in normalized_query
    ):
        query_key = "tnc_master"
    elif (
        "F957ATNC" in normalized_query
        and "F956MTNC" in normalized_query
        and (
            "PV_LEGAJO" in normalized_query
            or "WF_ACTIVE_EMPLOYEE" in normalized_query
            or "AREA_PERS_TXT" in normalized_query
        )
    ):
        query_key = "tnc_monitor"
    elif (
        "F957ATNC" in normalized_query
        and "F956MTNC" in normalized_query
    ):
        query_key = "tnc"
    elif (
        "FROM PV_DIA_LABORAL" in normalized_query
        and "FECHA" in normalized_query
        and "LEGAJO" in normalized_query
        and "JOIN" not in normalized_query
    ):
        query_key = "rend_premio_dias_pago"
    elif (
        "PV_ESCALA_DE_PREMIOS" in normalized_query
        and "PV_GRUPO_DE_FUNCIONES_CAB" in normalized_query
        and "PV_GRUPO_PRODUCTIVO_CAB" in normalized_query
        and "PICKING" in normalized_query
        and "A.NIVEL" in normalized_query
        and "A.PREMIO" in normalized_query
    ):
        query_key = "rend_premio_escalas"
    elif (
        "PV_LIQUIDAC_DIA_DET2" in normalized_query
        and "PROD_REAL" in normalized_query
        and "PROD_EQUIVAL_POR_SECTOR" in normalized_query
    ):
        query_key = "historia_productividad_legajo"
    elif (
        "PV_LIQUIDAC_DIA_DET2" in normalized_query
        and "SUM(B.PROD_REAL) AS PRODUCCION" in normalized_query
        and "ID_DE_UNIDAD_DE_PRODUCCION AS TIPO" in normalized_query
    ):
        query_key = "historia_productividad_bulk"
    elif (
        "F132HIST" in normalized_query
        and "FCREAREG" in normalized_query
        and "COPECREA" in normalized_query
        and "FECHA_LOGISTICA" not in normalized_query
        and "AS ACTIVIDAD" in normalized_query
    ):
        query_key = "plantel_legajo_actividades"
    elif (
        "PV_LIQUIDAC_DIA_DET3" in normalized_query
        and "TIEMPO_EXCEDIDO_EN_SEGUNDOS" in normalized_query
    ):
        query_key = "historia_tnc_legajo"
    elif (
        "F132HIST_HIST" in normalized_query
        and "COPECREA AS LEGAJO" in normalized_query
        and "CDESCRIP AS OPERACION" in normalized_query
    ):
        query_key = "historia_actividad_operaciones_bulk"
    elif (
        "F132HIST_HIST" in normalized_query
        and "CDESCRIP AS OPERACION" in normalized_query
    ):
        query_key = "historia_actividad_operaciones"
    elif (
        "F132HIST" in normalized_query
        and "VW_UBICACIONES_DIVISION" in normalized_query
        and "LEGAJOS AS" in normalized_query
        and "CDIVISIO" in normalized_query
        and "SELECT A.* FROM PRE A" in normalized_query
    ):
        query_key = "daily_productividad_raw"
    elif (
        "F132HIST" in normalized_query
        and "CDESCRIP" in normalized_query
        and "PICKING" in normalized_query
        and (
            "SUM(QCANTIDA) AS BULTOS" in normalized_query
            or "SUM(BULTOS) AS BULTOS" in normalized_query
            or "BULTOS_PICKING" in normalized_query
        )
        and (
            "VW_UBICACIONES_DIVISION" in normalized_query
            or "HS_PICKING" in normalized_query
        )
    ):
        query_key = "daily_picking_real"
    elif (
        "F602ASEC" in normalized_query
        and "REVISION PALETS ENTRADA" in normalized_query
        and "SUM(PALLETS) AS PALLETS" in normalized_query
        and "COUNT(DISTINCT LEGAJO) AS LEGAJOS" in normalized_query
    ):
        query_key = "daily_recepcion_real"
    elif (
        "F922TRAF" in normalized_query
        and "A.HOJARUTA" in normalized_query
        and "A.CARGADOR" in normalized_query
        and "A.FECIERRE" in normalized_query
        and "COUNT(DISTINCT" not in normalized_query
        and "CALMACEN = '93'" in normalized_query
    ):
        query_key = "daily_despacho_raw"
    elif (
        "F922TRAF" in normalized_query
        and "COUNT(DISTINCT" in normalized_query
        and "HOJARUTA" in normalized_query
        and "CARGADOR" in normalized_query
        and "CALMACEN = '93'" in normalized_query
    ):
        query_key = "daily_despacho_real"
    elif (
        "TR_DETALLE_DE_PALLET_NEW" in normalized_query
        and "CODIGODESECTOR AS SECTOR" in normalized_query
        and "BULTOS_PALLET" in normalized_query
        and "CODIGODEDIVISION" in normalized_query
    ):
        query_key = "plantel_optimo_demanda"
    elif (
        "TR_DETALLE_DE_PALLET_NEW" in normalized_query
        and "BULTOS_PICKING_PLANIFICADOS" in normalized_query
        and "PALLETS_SPC_PLANIFICADOS" in normalized_query
        and "VIAJES_PLANIFICADOS" in normalized_query
    ):
        query_key = "daily_planificacion"
    elif (
        "TR_DETALLE_DE_PALLET_NEW" in normalized_query
        and "BULTOS_PLANIFICADOS" in normalized_query
        and "PALLET DE PICKING" in normalized_query
    ):
        query_key = "daily_picking_plan"
    elif (
        "TR_VIAJE" in normalized_query
        and "VIAJES_PLANIFICADOS" in normalized_query
        and "CODIGODETIPODEDARSENA" in normalized_query
        and "NO_PICKING" in normalized_query
    ):
        query_key = "daily_spc_plan"
    elif (
        "TR_VIAJE" in normalized_query
        and "VIAJES_PLANIFICADOS" in normalized_query
        and "CODIGODETIPODEDARSENA" in normalized_query
    ):
        query_key = "daily_despacho_plan"
    elif (
        "F601SECT" in normalized_query
        and "GUARADO PALETS ENTRADA" in normalized_query
        and (
            "COUNT(PALLET) AS PALLETS" in normalized_query
            or "PALLETS_TOT_SURTIDO" in normalized_query
            or "HS_CLARK_TOTAL" in normalized_query
        )
    ):
        query_key = "daily_clark_real"
    elif (
        "F601SECT" in normalized_query
        and "GUARADO PALETS ENTRADA" in normalized_query
        and "PALLETS_DISTINTOS" in normalized_query
    ):
        query_key = "daily_clark_real"
    elif (
        "P505STPA" in normalized_query
        and "F209CONV" in normalized_query
        and "SUM(P505.QSTKFISI * F209.QCOECONV) AS UNIDADES" in normalized_query
    ):
        query_key = "stock_cd"
    elif (
        "F132HIST_HIST" in normalized_query
        and "SOURCE_TABLE" in normalized_query
        and "ENTREGA DE EQUIPO" in normalized_query
        and "DEVOLUCION DE EQUIPO" in normalized_query
    ):
        query_key = "gestion_productividad_picking"
    elif (
        "FROM VW_UBICACIONES_DIVISION" in normalized_query
        and "CPASILLO" in normalized_query
        and "CHUECOPA" in normalized_query
        and "CDIVISIO" in normalized_query
    ):
        query_key = "raw_sql_env"
    elif (
        "FROM F132HIST A" in normalized_query
        and "CUBIORIG" in normalized_query
        and "CZONAORI" in normalized_query
        and "QCANTIDA" in normalized_query
    ):
        query_key = "raw_sql_env"
    elif (
        "FROM F132HIST A" in normalized_query
        and "CDESCRIP AS OPERACION" in normalized_query
        and "COUNT(DISTINCT" in normalized_query
        and "SUM(A.QCANTIDA) AS BULTOS" in normalized_query
    ):
        query_key = "raw_sql_env"
    elif (
        "PV_ETAPA_CAB_HIST" in normalized_query
        and "PRODUCCION_EQUIV_POR_SECTOR" in normalized_query
        and "PV_DIA_LABORAL" in normalized_query
        and "PV_GRUPO_PRODUCTIVO_DET" in normalized_query
    ):
        query_key = "raw_sql_env"
    elif (
        "CNPEDIDO AS PEDIDO" in normalized_query
        and "UPPER(A.CDESCRIP) AS OPERACION" in normalized_query
        and "A.QCANTIDA AS CANTIDAD" not in normalized_query
        and "ORDER BY A.COPECREA, A.FCREAREG" in normalized_query
    ):
        query_key = "tiempos_muertos"
    elif (
        "F602ASEC" in normalized_query
        and "TRANSPORTE DE PALETS" in normalized_query
        and "B.CNSECTOR" in normalized_query
        and "ORACLE_NOW" in normalized_query
    ):
        query_key = "rendimiento_online"
    elif (
        "PV_LEGAJO" in normalized_query
        and "VW_UBICACIONES_DIVISION" in normalized_query
        and "UPPER(A.CDESCRIP) = 'PICKING'" in normalized_query
    ):
        query_key = "picking_analysis"
    elif "F132HIST_HIST" in normalized_query and "CUBIORIG AS UBICACION_CODIGO" in normalized_query:
        query_key = "picking_ubicaciones_hist"
    elif "PV_LEGAJO" in normalized_query and "VW_UBICACIONES_DIVISION" in normalized_query:
        query_key = "online"
    elif "VW_UBICACIONES_DIVISION" in normalized_query:
        query_key = "plantel"
    else:
        query_key = "productividad"

    command = [
        java_bin,
        "-cp",
        classpath,
        "OracleProductividadQuery",
        jdbc_url,
        user,
        password,
        fecha_desde,
        fecha_hasta,
        query_key,
    ]
    if query_key in {"historia_productividad_legajo", "historia_tnc_legajo", "historia_actividad_operaciones"}:
        command.append(str(legajo or ""))

    env = os.environ.copy()
    if query_key == "raw_sql_env":
        raw_query = query.replace(":fecha_desde", "?").replace(":fecha_hasta", "?")
        env["VIGIA_ORACLE_SQL_B64"] = base64.b64encode(raw_query.encode("utf-8")).decode("ascii")
        bind_values = []
        for char_idx, char in enumerate(raw_query):
            if char == "?":
                previous = raw_query[:char_idx]
                desde_count = previous.count("TO_DATE(?")
                bind_values.append(fecha_desde if len(bind_values) % 2 == 0 else fecha_hasta)
        env["VIGIA_ORACLE_BINDS_B64"] = ",".join(
            base64.b64encode(str(value).encode("utf-8")).decode("ascii")
            for value in bind_values
        )

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout_seconds if timeout_seconds is not None else int(os.getenv("PRODUCTIVE_DB_JDBC_TIMEOUT_SECONDS", "300")),
        env=env,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "No se pudo consultar Oracle via JDBC. "
            f"STDERR: {result.stderr.strip() or result.stdout.strip()}"
        )

    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"La respuesta JDBC no fue JSON válido. Salida: {result.stdout[:300]}"
        ) from exc


def _build_internal_summary(
    rows: list[dict[str, Any]],
    fecha_desde: str,
    fecha_hasta: str,
) -> dict[str, Any]:
    movimientos = []
    por_operario: dict[str, dict[str, Any]] = {}
    por_zona_global: dict[str, dict[str, Any]] = {}
    zonas_por_operario: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)

    for raw in rows:
        fh = raw.get("FHMOVIMIENTO")
        if isinstance(fh, str) and fh:
            try:
                fh = datetime.fromisoformat(fh)
            except ValueError:
                fh = None
        operario = _safe_str(raw.get("OPERARIO"))
        zona = _safe_str(raw.get("ZONAORIGEN"))
        cantidad = _safe_float(raw.get("CANTIDAD"))
        peso = _safe_float(raw.get("PESOREGISTRADO"))
        pallet = raw.get("NROPALLET")

        movimientos.append({
            "fh_movimiento": fh.isoformat() if hasattr(fh, "isoformat") else str(fh),
            "operario": operario,
            "zona": zona,
            "cantidad": cantidad,
            "peso_registrado": peso,
            "nro_pallet": str(pallet).strip() if pallet is not None else "",
        })

        if operario not in por_operario:
            por_operario[operario] = {
                "operario": operario,
                "movimientos": 0,
                "cantidad_total": 0.0,
                "peso_total": 0.0,
                "pallets": set(),
                "primer_movimiento": fh,
                "ultimo_movimiento": fh,
            }

        op = por_operario[operario]
        op["movimientos"] += 1
        op["cantidad_total"] += cantidad
        op["peso_total"] += peso
        if pallet is not None and str(pallet).strip():
            op["pallets"].add(str(pallet).strip())
        if fh and (op["primer_movimiento"] is None or fh < op["primer_movimiento"]):
            op["primer_movimiento"] = fh
        if fh and (op["ultimo_movimiento"] is None or fh > op["ultimo_movimiento"]):
            op["ultimo_movimiento"] = fh

        if zona not in por_zona_global:
            por_zona_global[zona] = {
                "zona": zona,
                "movimientos": 0,
                "cantidad_total": 0.0,
                "peso_total": 0.0,
                "operarios": set(),
                "primer_movimiento": fh,
                "ultimo_movimiento": fh,
            }
        zg = por_zona_global[zona]
        zg["movimientos"] += 1
        zg["cantidad_total"] += cantidad
        zg["peso_total"] += peso
        zg["operarios"].add(operario)
        if fh and (zg["primer_movimiento"] is None or fh < zg["primer_movimiento"]):
            zg["primer_movimiento"] = fh
        if fh and (zg["ultimo_movimiento"] is None or fh > zg["ultimo_movimiento"]):
            zg["ultimo_movimiento"] = fh

        if zona not in zonas_por_operario[operario]:
            zonas_por_operario[operario][zona] = {
                "zona": zona,
                "movimientos": 0,
                "cantidad_total": 0.0,
                "peso_total": 0.0,
                "primer_movimiento": fh,
                "ultimo_movimiento": fh,
            }
        zo = zonas_por_operario[operario][zona]
        zo["movimientos"] += 1
        zo["cantidad_total"] += cantidad
        zo["peso_total"] += peso
        if fh and (zo["primer_movimiento"] is None or fh < zo["primer_movimiento"]):
            zo["primer_movimiento"] = fh
        if fh and (zo["ultimo_movimiento"] is None or fh > zo["ultimo_movimiento"]):
            zo["ultimo_movimiento"] = fh

    operarios = []
    for operario, info in por_operario.items():
        horas_activas = _duration_hours(info["primer_movimiento"], info["ultimo_movimiento"])
        productividad_general = _productivity(info["cantidad_total"], horas_activas)
        productividad_mov_hora = _productivity(info["movimientos"], horas_activas)
        zonas = []
        for zona, zinfo in zonas_por_operario[operario].items():
            horas_zona = _duration_hours(zinfo["primer_movimiento"], zinfo["ultimo_movimiento"])
            zonas.append({
                "zona": zona,
                "movimientos": zinfo["movimientos"],
                "cantidad_total": round(zinfo["cantidad_total"], 2),
                "peso_total": round(zinfo["peso_total"], 2),
                "horas_activas": horas_zona,
                "productividad": _productivity(zinfo["cantidad_total"], horas_zona),
            })
        zonas.sort(key=lambda item: item["productividad"], reverse=True)
        operarios.append({
            "operario": operario,
            "movimientos": info["movimientos"],
            "cantidad_total": round(info["cantidad_total"], 2),
            "peso_total": round(info["peso_total"], 2),
            "pallets_unicos": len(info["pallets"]),
            "primer_movimiento": info["primer_movimiento"].isoformat() if info["primer_movimiento"] else None,
            "ultimo_movimiento": info["ultimo_movimiento"].isoformat() if info["ultimo_movimiento"] else None,
            "horas_activas": horas_activas,
            "productividad_general": productividad_general,
            "movimientos_por_hora": productividad_mov_hora,
            "zonas": zonas,
        })

    operarios.sort(
        key=lambda item: (item["productividad_general"], item["cantidad_total"]),
        reverse=True,
    )

    productividades = [o["productividad_general"] for o in operarios if o["productividad_general"] > 0]
    promedio = round(sum(productividades) / len(productividades), 2) if productividades else 0.0

    for item in operarios:
        item["desvio_vs_promedio_pct"] = round(
            ((item["productividad_general"] - promedio) / promedio) * 100, 2
        ) if promedio > 0 else 0.0
        item["estado"] = (
            "ok" if item["productividad_general"] >= promedio else
            "warn" if item["productividad_general"] >= promedio * 0.8 else
            "bad"
        )

    zonas = []
    for zona, info in por_zona_global.items():
        horas = _duration_hours(info["primer_movimiento"], info["ultimo_movimiento"])
        zonas.append({
            "zona": zona,
            "movimientos": info["movimientos"],
            "cantidad_total": round(info["cantidad_total"], 2),
            "peso_total": round(info["peso_total"], 2),
            "operarios": len(info["operarios"]),
            "horas_activas": horas,
            "productividad": _productivity(info["cantidad_total"], horas),
        })
    zonas.sort(key=lambda item: item["productividad"], reverse=True)

    total_cantidad = round(sum(o["cantidad_total"] for o in operarios), 2)
    total_peso = round(sum(o["peso_total"] for o in operarios), 2)
    total_movimientos = len(rows)
    top_operarios = operarios[:5]
    bottom_operarios = sorted(
        operarios,
        key=lambda item: (item["productividad_general"], item["cantidad_total"]),
    )[:5]

    alertas = []
    if operarios:
        if promedio > 0:
            bajos = [o for o in operarios if o["productividad_general"] < promedio * 0.8]
            if bajos:
                alertas.append(
                    f"{len(bajos)} operarios quedaron mas de 20% por debajo del promedio de la ventana."
                )
        if zonas:
            mejor_zona = zonas[0]
            peor_zona = zonas[-1]
            if mejor_zona["zona"] != peor_zona["zona"] and peor_zona["productividad"] > 0:
                brecha = round(mejor_zona["productividad"] - peor_zona["productividad"], 2)
                alertas.append(
                    f"La zona {mejor_zona['zona']} rindio {brecha} unidades/h por encima de {peor_zona['zona']}."
                )

    return {
        "rango": {
            "fecha_desde": fecha_desde,
            "fecha_hasta": fecha_hasta,
        },
        "resumen": {
            "movimientos_total": total_movimientos,
            "operarios_total": len(operarios),
            "zonas_total": len(zonas),
            "cantidad_total": total_cantidad,
            "peso_total": total_peso,
            "productividad_promedio": promedio,
        },
        "alertas_internas": alertas,
        "top_operarios": top_operarios,
        "bottom_operarios": bottom_operarios,
        "zonas": zonas,
        "operarios": operarios,
        "muestra_movimientos": movimientos[:200],
    }


async def _get_cached_run(db: aiosqlite.Connection, fecha_desde: str, fecha_hasta: str) -> aiosqlite.Row | None:
    db.row_factory = aiosqlite.Row
    async with db.execute(
        """
        SELECT *
        FROM productividad_analisis_runs
        WHERE rango_key = ?
        LIMIT 1
        """,
        (_rango_key(fecha_desde, fecha_hasta),),
    ) as cur:
        return await cur.fetchone()


async def _save_run_details(db: aiosqlite.Connection, run_id: int, resumen: dict[str, Any]) -> None:
    await db.execute("DELETE FROM productividad_analisis_operario WHERE run_id = ?", (run_id,))
    await db.execute("DELETE FROM productividad_analisis_operario_zona WHERE run_id = ?", (run_id,))
    await db.execute("DELETE FROM productividad_analisis_zona WHERE run_id = ?", (run_id,))

    for operario in resumen.get("operarios", []):
        await db.execute(
            """
            INSERT INTO productividad_analisis_operario (
                run_id, operario, movimientos, cantidad_total, peso_total, pallets_unicos,
                horas_activas, productividad_general, movimientos_por_hora,
                desvio_vs_promedio_pct, estado
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                operario.get("operario"),
                operario.get("movimientos", 0),
                operario.get("cantidad_total", 0.0),
                operario.get("peso_total", 0.0),
                operario.get("pallets_unicos", 0),
                operario.get("horas_activas", 0.0),
                operario.get("productividad_general", 0.0),
                operario.get("movimientos_por_hora", 0.0),
                operario.get("desvio_vs_promedio_pct", 0.0),
                operario.get("estado"),
            ),
        )
        for zona in operario.get("zonas", []):
            await db.execute(
                """
                INSERT INTO productividad_analisis_operario_zona (
                    run_id, operario, zona, movimientos, cantidad_total,
                    peso_total, horas_activas, productividad
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    operario.get("operario"),
                    zona.get("zona"),
                    zona.get("movimientos", 0),
                    zona.get("cantidad_total", 0.0),
                    zona.get("peso_total", 0.0),
                    zona.get("horas_activas", 0.0),
                    zona.get("productividad", 0.0),
                ),
            )

    for zona in resumen.get("zonas", []):
        await db.execute(
            """
            INSERT INTO productividad_analisis_zona (
                run_id, zona, movimientos, cantidad_total, peso_total,
                operarios, horas_activas, productividad
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                zona.get("zona"),
                zona.get("movimientos", 0),
                zona.get("cantidad_total", 0.0),
                zona.get("peso_total", 0.0),
                zona.get("operarios", 0),
                zona.get("horas_activas", 0.0),
                zona.get("productividad", 0.0),
            ),
        )


async def _create_or_replace_run(
    db: aiosqlite.Connection,
    fecha_desde: str,
    fecha_hasta: str,
    rows_count: int,
    resumen: dict[str, Any],
) -> int:
    resumen_hash = _hash_payload(resumen)
    await db.execute(
        """
        INSERT INTO productividad_analisis_runs (
            rango_key, fecha_desde, fecha_hasta, source_rows_count,
            resumen_hash, resumen_json, oracle_cached_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        ON CONFLICT(rango_key) DO UPDATE SET
            fecha_desde = excluded.fecha_desde,
            fecha_hasta = excluded.fecha_hasta,
            source_rows_count = excluded.source_rows_count,
            resumen_hash = excluded.resumen_hash,
            resumen_json = excluded.resumen_json,
            oracle_cached_at = CURRENT_TIMESTAMP,
            updated_at = CURRENT_TIMESTAMP,
            ia_provider = NULL,
            ia_model = NULL,
            ia_prompt_version = NULL,
            ia_summary_hash = NULL,
            ia_json = NULL,
            ia_generated_at = NULL
        """,
        (
            _rango_key(fecha_desde, fecha_hasta),
            fecha_desde,
            fecha_hasta,
            rows_count,
            resumen_hash,
            _canonical_json(resumen),
        ),
    )
    async with db.execute(
        "SELECT run_id FROM productividad_analisis_runs WHERE rango_key = ?",
        (_rango_key(fecha_desde, fecha_hasta),),
    ) as cur:
        row = await cur.fetchone()
    return row[0]


async def _historical_operario_stats(
    db: aiosqlite.Connection,
    run_id: int,
) -> dict[str, dict[str, float]]:
    stats = {}
    async with db.execute(
        """
        SELECT operario,
               COUNT(*) AS ventanas,
               ROUND(AVG(productividad_general), 2) AS promedio,
               ROUND(MIN(productividad_general), 2) AS minimo,
               ROUND(MAX(productividad_general), 2) AS maximo
        FROM productividad_analisis_operario
        WHERE run_id <> ?
        GROUP BY operario
        """,
        (run_id,),
    ) as cur:
        async for row in cur:
            stats[row[0]] = {
                "ventanas": row[1],
                "promedio": row[2] or 0.0,
                "minimo": row[3] or 0.0,
                "maximo": row[4] or 0.0,
            }
    return stats


async def _historical_zona_stats(
    db: aiosqlite.Connection,
    run_id: int,
) -> dict[str, dict[str, float]]:
    stats = {}
    async with db.execute(
        """
        SELECT zona,
               COUNT(*) AS ventanas,
               ROUND(AVG(productividad), 2) AS promedio,
               ROUND(MIN(productividad), 2) AS minimo,
               ROUND(MAX(productividad), 2) AS maximo
        FROM productividad_analisis_zona
        WHERE run_id <> ?
        GROUP BY zona
        """,
        (run_id,),
    ) as cur:
        async for row in cur:
            stats[row[0]] = {
                "ventanas": row[1],
                "promedio": row[2] or 0.0,
                "minimo": row[3] or 0.0,
                "maximo": row[4] or 0.0,
            }
    return stats


async def _enrich_summary_with_history(
    db: aiosqlite.Connection,
    run_id: int,
    resumen: dict[str, Any],
) -> dict[str, Any]:
    operario_stats = await _historical_operario_stats(db, run_id)
    zona_stats = await _historical_zona_stats(db, run_id)

    comparativas_operario = []
    for operario in resumen.get("operarios", []):
        hist = operario_stats.get(operario["operario"])
        if hist and hist["ventanas"] > 0:
            delta = round(operario["productividad_general"] - hist["promedio"], 2)
            delta_pct = round((delta / hist["promedio"]) * 100, 2) if hist["promedio"] > 0 else 0.0
            operario["historico"] = {
                "ventanas": hist["ventanas"],
                "promedio_productividad": hist["promedio"],
                "minimo_productividad": hist["minimo"],
                "maximo_productividad": hist["maximo"],
                "delta_vs_promedio": delta,
                "delta_vs_promedio_pct": delta_pct,
            }
            comparativas_operario.append({
                "operario": operario["operario"],
                "actual": operario["productividad_general"],
                "promedio_historico": hist["promedio"],
                "delta": delta,
                "delta_pct": delta_pct,
                "ventanas": hist["ventanas"],
            })
        else:
            operario["historico"] = None

    comparativas_zona = []
    for zona in resumen.get("zonas", []):
        hist = zona_stats.get(zona["zona"])
        if hist and hist["ventanas"] > 0:
            delta = round(zona["productividad"] - hist["promedio"], 2)
            delta_pct = round((delta / hist["promedio"]) * 100, 2) if hist["promedio"] > 0 else 0.0
            zona["historico"] = {
                "ventanas": hist["ventanas"],
                "promedio_productividad": hist["promedio"],
                "minimo_productividad": hist["minimo"],
                "maximo_productividad": hist["maximo"],
                "delta_vs_promedio": delta,
                "delta_vs_promedio_pct": delta_pct,
            }
            comparativas_zona.append({
                "zona": zona["zona"],
                "actual": zona["productividad"],
                "promedio_historico": hist["promedio"],
                "delta": delta,
                "delta_pct": delta_pct,
                "ventanas": hist["ventanas"],
            })
        else:
            zona["historico"] = None

    comparativas_operario.sort(key=lambda item: item["delta_pct"])
    comparativas_zona.sort(key=lambda item: item["delta_pct"])
    caidos = [item for item in comparativas_operario if item["delta_pct"] <= -15]
    destacados = sorted(comparativas_operario, key=lambda item: item["delta_pct"], reverse=True)[:5]
    zonas_caidas = [item for item in comparativas_zona if item["delta_pct"] <= -15]

    alertas = list(resumen.get("alertas_internas", []))
    if caidos:
        alertas.append(
            f"{len(caidos)} operarios quedaron al menos 15% por debajo de su promedio historico."
        )
    if zonas_caidas:
        alertas.append(
            f"{len(zonas_caidas)} zonas quedaron al menos 15% por debajo de su productividad historica."
        )

    resumen["alertas_internas"] = alertas
    resumen["historico"] = {
        "muestras_operario": sum(1 for item in comparativas_operario if item["ventanas"] > 0),
        "muestras_zona": sum(1 for item in comparativas_zona if item["ventanas"] > 0),
        "operarios_mas_bajos_vs_historico": caidos[:5],
        "operarios_mas_altos_vs_historico": destacados[:5],
        "zonas_mas_bajas_vs_historico": zonas_caidas[:5],
        "zonas_mas_altas_vs_historico": sorted(
            comparativas_zona, key=lambda item: item["delta_pct"], reverse=True
        )[:5],
    }
    return resumen


async def _finalize_run_summary(
    db: aiosqlite.Connection,
    run_id: int,
    resumen: dict[str, Any],
) -> dict[str, Any]:
    resumen_hash = _hash_payload(resumen)
    await db.execute(
        """
        UPDATE productividad_analisis_runs
        SET resumen_hash = ?,
            resumen_json = ?,
            updated_at = CURRENT_TIMESTAMP
        WHERE run_id = ?
        """,
        (resumen_hash, _canonical_json(resumen), run_id),
    )
    return resumen


async def _get_cached_internal_summary(
    fecha_desde: str,
    fecha_hasta: str,
) -> dict[str, Any] | None:
    async with aiosqlite.connect(DB_PATH) as db:
        row = await _get_cached_run(db, fecha_desde, fecha_hasta)
        if not row or not row["resumen_json"]:
            return None
        resumen = json.loads(row["resumen_json"])
        resumen["cache"] = {
            "interno_cache_hit": True,
            "run_id": row["run_id"],
            "oracle_cached_at": row["oracle_cached_at"],
        }
        return resumen


async def build_or_get_internal_analysis(
    fecha_desde: str,
    fecha_hasta: str,
    force_refresh: bool = False,
) -> dict[str, Any]:
    cached = await _get_cached_internal_summary(fecha_desde, fecha_hasta)
    if cached and not force_refresh:
        return cached

    if _productive_db_local_only_enabled():
        if cached:
            return cached
        raise RuntimeError(
            "Modo solo local activo: no se consulto Oracle y no existe cache local para ese rango. "
            "Probá con un rango ya cargado en vigia.db o desactivá PRODUCTIVE_DB_LOCAL_ONLY."
        )

    rows = await asyncio.to_thread(_query_productive_db, fecha_desde, fecha_hasta)
    resumen = _build_internal_summary(rows, fecha_desde, fecha_hasta)

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        run_id = await _create_or_replace_run(db, fecha_desde, fecha_hasta, len(rows), resumen)
        await _save_run_details(db, run_id, resumen)
        resumen = await _enrich_summary_with_history(db, run_id, resumen)
        resumen = await _finalize_run_summary(db, run_id, resumen)
        await db.commit()

    resumen["cache"] = {
        "interno_cache_hit": False,
        "run_id": run_id,
    }
    return resumen


def _build_ai_context(resumen_interno: dict[str, Any]) -> str:
    resumen = resumen_interno.get("resumen", {})
    top = resumen_interno.get("top_operarios", [])[:5]
    bottom = resumen_interno.get("bottom_operarios", [])[:5]
    zonas = resumen_interno.get("zonas", [])[:8]
    alertas = resumen_interno.get("alertas_internas", [])
    historico = resumen_interno.get("historico", {})
    historico_bajos = historico.get("operarios_mas_bajos_vs_historico", [])[:5]
    historico_zonas = historico.get("zonas_mas_bajas_vs_historico", [])[:5]

    return "\n".join([
        "ANALISIS INTERNO DE PRODUCTIVIDAD PICKING",
        f"Rango: {resumen_interno.get('rango', {}).get('fecha_desde')} a {resumen_interno.get('rango', {}).get('fecha_hasta')}",
        "",
        "RESUMEN GENERAL",
        f"- Movimientos: {resumen.get('movimientos_total', 0)}",
        f"- Operarios: {resumen.get('operarios_total', 0)}",
        f"- Zonas: {resumen.get('zonas_total', 0)}",
        f"- Cantidad total: {resumen.get('cantidad_total', 0)}",
        f"- Peso total: {resumen.get('peso_total', 0)}",
        f"- Productividad promedio: {resumen.get('productividad_promedio', 0)} unidades/h",
        "",
        "ALERTAS INTERNAS",
        *([f"- {a}" for a in alertas] or ["- Sin alertas internas destacadas."]),
        "",
        "TOP OPERARIOS",
        *[
            f"- {o['operario']}: {o['productividad_general']} unidades/h, "
            f"{o['cantidad_total']} unidades, {o['movimientos']} movimientos, "
            f"desvio {o['desvio_vs_promedio_pct']}%"
            for o in top
        ],
        "",
        "OPERARIOS CON MENOR PRODUCTIVIDAD",
        *[
            f"- {o['operario']}: {o['productividad_general']} unidades/h, "
            f"{o['cantidad_total']} unidades, {o['movimientos']} movimientos, "
            f"desvio {o['desvio_vs_promedio_pct']}%"
            for o in bottom
        ],
        "",
        "PRODUCTIVIDAD POR ZONA",
        *[
            f"- {z['zona']}: {z['productividad']} unidades/h, {z['cantidad_total']} unidades, "
            f"{z['movimientos']} movimientos, {z['operarios']} operarios"
            for z in zonas
        ],
        "",
        "COMPARATIVAS HISTORICAS",
        f"- Operarios con baseline historico: {historico.get('muestras_operario', 0)}",
        f"- Zonas con baseline historico: {historico.get('muestras_zona', 0)}",
        *[
            f"- Operario {o['operario']}: actual {o['actual']} vs historico {o['promedio_historico']} unidades/h "
            f"({o['delta_pct']}%) en {o['ventanas']} ventanas"
            for o in historico_bajos
        ],
        *[
            f"- Zona {z['zona']}: actual {z['actual']} vs historico {z['promedio_historico']} unidades/h "
            f"({z['delta_pct']}%) en {z['ventanas']} ventanas"
            for z in historico_zonas
        ],
    ])


async def build_or_get_ai_analysis(
    resumen_interno: dict[str, Any],
    provider: str,
    force_refresh: bool = False,
) -> dict[str, Any]:
    provider = (provider or os.getenv("AI_PROVIDER", "claude")).lower()
    rango = resumen_interno.get("rango", {})
    fecha_desde = rango.get("fecha_desde")
    fecha_hasta = rango.get("fecha_hasta")
    if not fecha_desde or not fecha_hasta:
        raise ValueError("El resumen interno no contiene rango fecha_desde/fecha_hasta.")

    resumen_hash = _hash_payload(resumen_interno)
    cached_row = None
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cached_row = await _get_cached_run(db, fecha_desde, fecha_hasta)
        if (
            not force_refresh
            and cached_row
            and cached_row["ia_json"]
            and cached_row["ia_provider"] == provider
            and cached_row["ia_prompt_version"] == AI_PROMPT_VERSION
            and cached_row["ia_summary_hash"] == resumen_hash
        ):
            payload = json.loads(cached_row["ia_json"])
            payload["cache"] = {
                "ia_cache_hit": True,
                "run_id": cached_row["run_id"],
                "ia_generated_at": cached_row["ia_generated_at"],
            }
            return payload

    context = _build_ai_context(resumen_interno)
    raw_text, model_used = await _call_ai(
        provider,
        SYSTEM_PRODUCTIVIDAD_ANALISIS,
        [{"role": "user", "content": context}],
    )
    parsed = json.loads(_extract_json(raw_text))
    payload = {
        "provider": provider,
        "model_used": model_used,
        "analisis": parsed,
        "cache": {
            "ia_cache_hit": False,
            "run_id": cached_row["run_id"] if cached_row else None,
        },
    }

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            UPDATE productividad_analisis_runs
            SET ia_provider = ?,
                ia_model = ?,
                ia_prompt_version = ?,
                ia_summary_hash = ?,
                ia_json = ?,
                ia_generated_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE rango_key = ?
            """,
            (
                provider,
                model_used,
                AI_PROMPT_VERSION,
                resumen_hash,
                _canonical_json({
                    "provider": provider,
                    "model_used": model_used,
                    "analisis": parsed,
                }),
                _rango_key(fecha_desde, fecha_hasta),
            ),
        )
        await db.commit()

    return payload


@router.get("/analisis/interno")
async def get_analisis_interno(
    fecha_desde: str = Query(..., description="YYYY-MM-DD HH:MM:SS"),
    fecha_hasta: str = Query(..., description="YYYY-MM-DD HH:MM:SS"),
    force_refresh: bool = Query(False, description="Si true, rehace la consulta a Oracle"),
):
    dt_desde = _parse_dt(fecha_desde, "fecha_desde")
    dt_hasta = _parse_dt(fecha_hasta, "fecha_hasta")
    if dt_hasta <= dt_desde:
        raise HTTPException(status_code=400, detail="fecha_hasta debe ser mayor a fecha_desde")

    try:
        return await build_or_get_internal_analysis(fecha_desde, fecha_hasta, force_refresh=force_refresh)
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    except Exception as exc:
        logger.exception("Error consultando BD productiva")
        raise HTTPException(status_code=500, detail=f"No se pudo consultar la BD productiva: {exc}")


@router.post("/analisis/ia")
async def post_analisis_ia(req: AnalisisIARequest):
    provider = (req.provider or os.getenv("AI_PROVIDER", "claude")).lower()

    try:
        return await build_or_get_ai_analysis(
            req.resumen_interno,
            provider=provider,
            force_refresh=req.force_refresh,
        )
    except Exception as exc:
        logger.exception("Error generando analisis IA")
        raise HTTPException(status_code=500, detail=f"No se pudo generar el analisis IA: {exc}")


async def _get_cached_picking_analysis_rows(fecha: str, turno_key: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT r.*
            FROM picking_analysis_cache_rows r
            JOIN picking_analysis_cache_runs run
              ON run.cache_run_id = r.cache_run_id
            WHERE run.fecha = ? AND run.turno_key = ?
            ORDER BY r.fh_movimiento, r.copecrea
            """,
            (fecha, turno_key),
        ) as cur:
            async for row in cur:
                rows.append(
                    {
                        "ALMACEN": row["almacen"],
                        "COPECREA": row["copecrea"],
                        "OPERARIO": row["operario"],
                        "FH_MOVIMIENTO": row["fh_movimiento"],
                        "ZONA_ORIGEN": row["zona_origen"],
                        "UBIC_ORIGEN": row["ubic_origen"],
                        "NRO_PALLET": row["nro_pallet"],
                        "CANTIDAD": row["cantidad"],
                        "PESO": row["peso"],
                        "REFERENCIA": row["referencia"],
                    }
                )
    return rows


async def _store_cached_picking_analysis_rows(
    *,
    fecha: str,
    turno_key: str,
    turno_label: str,
    fecha_desde: str,
    fecha_hasta: str,
    rows: list[dict[str, Any]],
    source_name: str = "oracle_productiva",
) -> int:
    async with _SQLITE_WRITE_LOCK:
      async with aiosqlite.connect(DB_PATH, timeout=SQLITE_BUSY_TIMEOUT_SECONDS) as db:
        await db.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        await db.execute("PRAGMA foreign_keys = ON")
        existing = await db.execute(
            "SELECT cache_run_id FROM picking_analysis_cache_runs WHERE fecha = ? AND turno_key = ?",
            (fecha, turno_key),
        )
        existing_row = await existing.fetchone()
        if existing_row:
            cache_run_id = existing_row[0]
            await db.execute(
                "DELETE FROM picking_analysis_cache_rows WHERE cache_run_id = ?",
                (cache_run_id,),
            )
            await db.execute(
                """
                UPDATE picking_analysis_cache_runs
                SET turno_label = ?,
                    fecha_desde = ?,
                    fecha_hasta = ?,
                    source_name = ?,
                    source_rows_count = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE cache_run_id = ?
                """,
                (turno_label, fecha_desde, fecha_hasta, source_name, len(rows), cache_run_id),
            )
        else:
            cursor = await db.execute(
                """
                INSERT INTO picking_analysis_cache_runs (
                    fecha, turno_key, turno_label, fecha_desde, fecha_hasta, source_name, source_rows_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (fecha, turno_key, turno_label, fecha_desde, fecha_hasta, source_name, len(rows)),
            )
            cache_run_id = cursor.lastrowid

        payload = []
        for row in rows:
            fh_movimiento = str(row.get("FH_MOVIMIENTO") or "")
            copecrea = _safe_str(row.get("COPECREA"), "")
            ubic_origen = _safe_str(row.get("UBIC_ORIGEN"), "")
            nro_pallet = _safe_str(row.get("NRO_PALLET"), "")
            cantidad = _safe_float(row.get("CANTIDAD"))
            payload.append(
                (
                    _picking_cache_row_uid(fecha, turno_key, fh_movimiento, copecrea, ubic_origen, nro_pallet, cantidad),
                    cache_run_id,
                    fecha,
                    turno_key,
                    fh_movimiento,
                    copecrea,
                    _safe_str(row.get("OPERARIO"), ""),
                    _safe_str(row.get("ALMACEN"), "SIN MAPEAR"),
                    _safe_str(row.get("ZONA_ORIGEN"), ""),
                    ubic_origen,
                    nro_pallet,
                    cantidad,
                    _safe_float(row.get("PESO")),
                    _safe_str(row.get("REFERENCIA"), ""),
                )
            )
        await db.executemany(
            """
            INSERT OR REPLACE INTO picking_analysis_cache_rows (
                row_uid, cache_run_id, fecha, turno_key, fh_movimiento, copecrea, operario, almacen,
                zona_origen, ubic_origen, nro_pallet, cantidad, peso, referencia
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            payload,
        )
        await db.commit()
    return len(payload)


async def _get_picking_cache_run_row(fecha: str, turno_key: str) -> aiosqlite.Row | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT *
            FROM picking_analysis_cache_runs
            WHERE fecha = ? AND turno_key = ?
            LIMIT 1
            """,
            (fecha, turno_key),
        ) as cur:
            return await cur.fetchone()


async def _picking_cache_is_complete_for_closed_turn(cached_run: aiosqlite.Row | None, fecha_hasta: str) -> bool:
    if not cached_run:
        return False
    if _safe_str(cached_run["fecha_hasta"], "") != fecha_hasta:
        return False
    try:
        end_dt = _parse_dt(fecha_hasta, "fecha_hasta")
    except HTTPException:
        return False
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT COUNT(*) AS rows_count,
                   MAX(fh_movimiento) AS max_fh_movimiento
            FROM picking_analysis_cache_rows
            WHERE cache_run_id = ?
            """,
            (cached_run["cache_run_id"],),
        ) as cur:
            stats = await cur.fetchone()
    if not stats or int(stats["rows_count"] or 0) <= 0:
        return False
    max_fh = _safe_str(stats["max_fh_movimiento"], "")
    if not max_fh:
        return False
    try:
        max_dt = _parse_dt(max_fh.replace("T", " ")[:19], "max_fh_movimiento")
    except HTTPException:
        return False
    minutes_to_close = (end_dt - max_dt).total_seconds() / 60
    return minutes_to_close <= PICKING_CACHE_CLOSED_TURN_TOLERANCE_MINUTES


async def _update_picking_cache_run_hash(
    *,
    fecha: str,
    turno_key: str,
    resumen_hash: str,
) -> None:
    async with _SQLITE_WRITE_LOCK:
      async with aiosqlite.connect(DB_PATH, timeout=SQLITE_BUSY_TIMEOUT_SECONDS) as db:
        await db.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        await db.execute(
            """
            UPDATE picking_analysis_cache_runs
            SET resumen_hash = ?
            WHERE fecha = ? AND turno_key = ?
            """,
            (resumen_hash, fecha, turno_key),
        )
        await db.commit()


async def _update_picking_cache_run_ia(
    *,
    fecha: str,
    turno_key: str,
    provider: str,
    model_used: str,
    summary_hash: str,
    ia_payload: dict[str, Any],
) -> None:
    async with _SQLITE_WRITE_LOCK:
      async with aiosqlite.connect(DB_PATH, timeout=SQLITE_BUSY_TIMEOUT_SECONDS) as db:
        await db.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        await db.execute(
            """
            UPDATE picking_analysis_cache_runs
            SET ia_provider = ?,
                ia_model = ?,
                ia_prompt_version = ?,
                ia_summary_hash = ?,
                ia_json = ?,
                ia_generated_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE fecha = ? AND turno_key = ?
            """,
            (
                provider,
                model_used,
                PICKING_ANALISIS_IA_PROMPT_VERSION,
                summary_hash,
                _canonical_json(ia_payload),
                fecha,
                turno_key,
            ),
        )
        await db.commit()


async def _get_hourly_trend_ia_cache(cache_key: str) -> aiosqlite.Row | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT *
            FROM productividad_hourly_ia_cache
            WHERE cache_key = ?
            LIMIT 1
            """,
            (cache_key,),
        ) as cur:
            return await cur.fetchone()


async def _store_hourly_trend_ia_cache(
    *,
    cache_key: str,
    provider: str,
    model_used: str,
    summary_hash: str,
    request_payload: dict[str, Any],
    ia_payload: dict[str, Any],
) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO productividad_hourly_ia_cache (
                cache_key, provider, model_used, prompt_version, summary_hash,
                request_json, ia_json, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(cache_key) DO UPDATE SET
                provider = excluded.provider,
                model_used = excluded.model_used,
                prompt_version = excluded.prompt_version,
                summary_hash = excluded.summary_hash,
                request_json = excluded.request_json,
                ia_json = excluded.ia_json,
                updated_at = CURRENT_TIMESTAMP
            """,
            (
                cache_key,
                provider,
                model_used,
                HOURLY_TREND_IA_PROMPT_VERSION,
                summary_hash,
                _canonical_json(request_payload),
                _canonical_json(ia_payload),
            ),
        )
        await db.commit()


def _build_hourly_trend_ia_context(resumen: dict[str, Any]) -> str:
    return "\n".join(
        [
            "ANALISIS DE TENDENCIA PRODUCTIVIDAD POR HORA",
            f"Contexto: {json.dumps(resumen.get('contexto', {}), ensure_ascii=False)}",
            f"KPIs: {json.dumps(resumen.get('kpis', {}), ensure_ascii=False)}",
            f"Horas: {json.dumps(resumen.get('horas', []), ensure_ascii=False)}",
            f"Diagnostico local: {json.dumps(resumen.get('diagnostico_local', {}), ensure_ascii=False)}",
            f"Alertas: {json.dumps(resumen.get('alertas', {}), ensure_ascii=False)}",
            "Prioriza acciones operativas concretas para supervisor, sin tecnicismos innecesarios.",
        ]
    )


def _build_online_operativo_ia_context(resumen: dict[str, Any]) -> str:
    return "\n".join(
        [
            "PRODUCTIVIDAD ONLINE - ACCIONES OPERATIVAS",
            f"Contexto: {json.dumps(resumen.get('contexto', {}), ensure_ascii=False)}",
            f"Resumen: {json.dumps(resumen.get('summary', {}), ensure_ascii=False)}",
            f"Operaciones: {json.dumps(resumen.get('operaciones', []), ensure_ascii=False)}",
            f"Casos priorizados: {json.dumps(resumen.get('casos', []), ensure_ascii=False)}",
            "Prioriza a quien revisar ahora, donde actuar y que validar en piso.",
        ]
    )


def _picking_idle_threshold_minutes(
    pedido_cambio: bool,
    pallet_cambio: bool,
    almacen_cambio: bool,
    transporte_pallets: bool = False,
    pedido_threshold: int = 10,
    pallet_threshold: int = 15,
    almacen_threshold: int = 25,
    transporte_extra: int = 10,
) -> int:
    if almacen_cambio:
        base = almacen_threshold
    elif pallet_cambio:
        base = pallet_threshold
    elif pedido_cambio:
        base = pedido_threshold
    else:
        base = pedido_threshold
    return base + (transporte_extra if transporte_pallets else 0)


def _picking_idle_severity(
    minutos: float,
    umbral: int,
    almacen_cambio: bool,
    intermedias_count: int,
    transporte_pallets: bool = False,
) -> str:
    excess = minutos - umbral
    if transporte_pallets and excess < 10:
        return "info"
    if almacen_cambio and excess < 10:
        return "info"
    if intermedias_count > 0 and excess < 10:
        return "media"
    if excess >= 15:
        return "alta"
    if excess >= 5:
        return "media"
    return "baja"


def _build_picking_warehouse_crossings(
    by_operator: dict[str, list[dict[str, Any]]],
    ventana_minutos: int = 15,
) -> dict[str, Any]:
    transferencias: list[dict[str, Any]] = []
    for legajo, rows in by_operator.items():
        prev_pick = None
        for row in rows:
            if row["operacion"] != "PICKING":
                continue
            if prev_pick is not None:
                almacen_origen = prev_pick["almacen"]
                almacen_destino = row["almacen"]
                if (
                    almacen_origen
                    and almacen_destino
                    and almacen_origen != "SIN MAPEAR"
                    and almacen_destino != "SIN MAPEAR"
                    and almacen_origen != almacen_destino
                ):
                    minutos = round(max((row["fh_dt"] - prev_pick["fh_dt"]).total_seconds() / 60, 0), 1)
                    transferencias.append(
                        {
                            "copecrea": legajo,
                            "operario": row["operario"] or prev_pick["operario"] or legajo,
                            "desde": prev_pick["fh_movimiento"],
                            "hasta": row["fh_movimiento"],
                            "desde_dt": prev_pick["fh_dt"],
                            "hasta_dt": row["fh_dt"],
                            "almacen_origen": almacen_origen,
                            "almacen_destino": almacen_destino,
                            "pedido_anterior": prev_pick["pedido"],
                            "pedido_nuevo": row["pedido"],
                            "pallet_anterior": prev_pick["pallet"],
                            "pallet_nuevo": row["pallet"],
                            "minutos": minutos,
                        }
                    )
            prev_pick = row

    crossings: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for idx, left in enumerate(transferencias):
        for right in transferencias[idx + 1:]:
            if left["copecrea"] == right["copecrea"]:
                continue
            if (
                left["almacen_origen"] != right["almacen_destino"]
                or left["almacen_destino"] != right["almacen_origen"]
            ):
                continue
            left_start = left["desde_dt"]
            left_end = left["hasta_dt"]
            right_start = right["desde_dt"]
            right_end = right["hasta_dt"]
            overlap_seconds = max(
                (min(left_end, right_end) - max(left_start, right_start)).total_seconds(),
                0,
            )
            start_gap_minutes = abs((left_start - right_start).total_seconds()) / 60
            if overlap_seconds <= 0 and start_gap_minutes > ventana_minutos:
                continue
            pair_key = tuple(sorted([f"{left['copecrea']}|{left['desde']}", f"{right['copecrea']}|{right['desde']}"]))
            if pair_key in seen_pairs:
                continue
            seen_pairs.add(pair_key)
            overlap_minutes = round(overlap_seconds / 60, 1)
            simultaneo = overlap_minutes > 0
            severity = (
                "alta"
                if simultaneo and min(left["minutos"], right["minutos"]) >= 10
                else "media"
                if simultaneo or start_gap_minutes <= 5
                else "baja"
            )
            crossings.append(
                {
                    "ruta": f"{left['almacen_origen']} <-> {left['almacen_destino']}",
                    "almacen_a": left["almacen_origen"],
                    "almacen_b": left["almacen_destino"],
                    "operario_a": left["operario"],
                    "copecrea_a": left["copecrea"],
                    "desde_a": left["desde"],
                    "hasta_a": left["hasta"],
                    "minutos_a": left["minutos"],
                    "operario_b": right["operario"],
                    "copecrea_b": right["copecrea"],
                    "desde_b": right["desde"],
                    "hasta_b": right["hasta"],
                    "minutos_b": right["minutos"],
                    "overlap_minutos": overlap_minutes,
                    "gap_inicio_minutos": round(start_gap_minutes, 1),
                    "simultaneo": simultaneo,
                    "severidad": severity,
                    "accion_sugerida": "Revisar si conviene intercambiar asignaciones o consolidar la ola por almacen antes del traslado.",
                }
            )

    crossings.sort(
        key=lambda item: (
            {"alta": 3, "media": 2, "baja": 1}.get(item["severidad"], 0),
            item["overlap_minutos"],
            -item["gap_inicio_minutos"],
        ),
        reverse=True,
    )
    return {
        "transferencias": [
            {key: value for key, value in item.items() if not key.endswith("_dt")}
            for item in transferencias
        ],
        "cruces": crossings[:100],
        "summary": {
            "transferencias_almacen_total": len(transferencias),
            "cruces_almacen_total": len(crossings),
            "cruces_almacen_altos": sum(1 for item in crossings if item["severidad"] == "alta"),
            "minutos_cruce_total": round(sum(item["overlap_minutos"] for item in crossings), 1),
            "rutas_cruzadas": len({item["ruta"] for item in crossings}),
            "ventana_cruce_minutos": ventana_minutos,
        },
    }


def _is_transporte_pallets_operation(value: str) -> bool:
    return _normalize_operacion_name(value) in {"TRANSPORTE DE PALETS", "TRANSPORTE DE PALLETS"}


def _build_picking_idle_analysis(
    detail_rows: list[dict[str, Any]],
    tnc_rows: list[dict[str, Any]],
    fecha: str,
    turno_key: str,
    fecha_desde: str,
    fecha_hasta: str,
    pedido_threshold: int = 10,
    pallet_threshold: int = 15,
    almacen_threshold: int = 25,
    transporte_extra: int = 10,
) -> dict[str, Any]:
    tnc_by_operator: dict[str, list[dict[str, Any]]] = defaultdict(list)
    tnc_daily_groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in tnc_rows:
        fh_text = str(row.get("FECHA_INICIO") or "").replace("T", " ")[:19]
        if not fh_text:
            continue
        try:
            fh_dt = _parse_dt(fh_text, "fecha_inicio")
        except HTTPException:
            continue
        legajo = _safe_str(row.get("LEGAJO"), "")
        if not legajo:
            continue
        segundos = _safe_float(row.get("TIEMPO_ACUMULADO"))
        minutos = round(segundos / 60, 1)
        tope = int(_safe_float(row.get("MINUTOS_TOPE")))
        codigo = _safe_str(row.get("CODIGO_TNC"), "")
        descripcion = _safe_str(row.get("DESCRIPCION_TNC"), "TNC")
        fecha_tnc = fh_dt.date().isoformat()
        item = {
            "fh_dt": fh_dt,
            "fecha_hora": fh_dt.strftime("%Y-%m-%d %H:%M:%S"),
            "fecha": fecha_tnc,
            "codigo": codigo,
            "descripcion": descripcion,
            "segundos": round(segundos, 1),
            "minutos": minutos,
            "tope": tope,
        }
        group_key = (legajo, codigo or descripcion, fecha_tnc)
        group = tnc_daily_groups.setdefault(
            group_key,
            {
                "legajo": legajo,
                "fecha": fecha_tnc,
                "codigo": codigo,
                "descripcion": descripcion,
                "tope": tope,
                "items": [],
                "minutos": 0.0,
            },
        )
        group["items"].append(item)
        group["minutos"] = round(_safe_float(group.get("minutos")) + minutos, 1)
        group["tope"] = max(int(group.get("tope") or 0), tope)
        tnc_by_operator[legajo].append(item)

    for group in tnc_daily_groups.values():
        total = round(_safe_float(group.get("minutos")), 1)
        tope = int(_safe_float(group.get("tope")))
        descontable_total = round(min(total, tope), 1) if tope > 0 else total
        exceso_total = round(max(total - tope, 0), 1) if tope > 0 else 0.0
        factor = (descontable_total / total) if total > 0 else 0.0
        for item in group["items"]:
            item["grupo_diario_minutos"] = total
            item["grupo_diario_tope"] = tope
            item["grupo_diario_exceso_minutos"] = exceso_total
            item["descontable_minutos"] = round(item["minutos"] * factor, 1) if tope > 0 else item["minutos"]
            item["excedido"] = bool(exceso_total > 0)

    normalized = []
    for idx, row in enumerate(detail_rows):
        fh_text = str(row.get("FH_MOVIMIENTO") or "").replace("T", " ")[:19]
        if not fh_text:
            continue
        try:
            fh_dt = _parse_dt(fh_text, "fh_movimiento")
        except HTTPException:
            continue
        normalized.append(
            {
                "idx": idx,
                "fh_dt": fh_dt,
                "fh_movimiento": fh_dt.strftime("%Y-%m-%d %H:%M:%S"),
                "pallet": _safe_str(row.get("NRO_PALLET"), ""),
                "pedido": _safe_str(row.get("PEDIDO"), ""),
                "copecrea": _safe_str(row.get("COPECREA"), ""),
                "operario": _safe_str(row.get("OPERARIO"), ""),
                "operacion": _normalize_operacion_name(_safe_str(row.get("OPERACION"), "")),
                "almacen": _safe_str(row.get("ALMACEN"), "SIN MAPEAR"),
            }
        )

    normalized.sort(key=lambda item: (item["copecrea"], item["fh_dt"], item["idx"]))
    by_operator: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in normalized:
        by_operator[row["copecrea"]].append(row)

    warehouse_crossings = _build_picking_warehouse_crossings(by_operator)
    cases = []
    operators_with_case = set()
    for legajo, rows in by_operator.items():
        prev_pick_index = None
        for current_index, row in enumerate(rows):
            if row["operacion"] != "PICKING":
                continue
            if prev_pick_index is None:
                prev_pick_index = current_index
                continue

            prev = rows[prev_pick_index]
            pedido_cambio = bool(prev["pedido"] or row["pedido"]) and prev["pedido"] != row["pedido"]
            pallet_cambio = bool(prev["pallet"] or row["pallet"]) and prev["pallet"] != row["pallet"]
            almacen_cambio = bool(prev["almacen"] or row["almacen"]) and prev["almacen"] != row["almacen"]
            minutos = round(max((row["fh_dt"] - prev["fh_dt"]).total_seconds() / 60, 0), 1)
            intermedias = rows[prev_pick_index + 1:current_index]
            operaciones_intermedias = [
                item["operacion"] or "SIN OPERACION"
                for item in intermedias
                if item["operacion"] and item["operacion"] != "PICKING"
            ]
            transporte_pallets = any(_is_transporte_pallets_operation(item) for item in operaciones_intermedias)
            tnc_items = [
                {
                    "fecha_hora": item["fecha_hora"],
                    "codigo": item["codigo"],
                    "descripcion": item["descripcion"],
                    "segundos": item["segundos"],
                    "minutos": item["minutos"],
                    "tope": item["tope"],
                    "grupo_diario_minutos": item.get("grupo_diario_minutos", item["minutos"]),
                    "grupo_diario_tope": item.get("grupo_diario_tope", item["tope"]),
                    "grupo_diario_exceso_minutos": item.get("grupo_diario_exceso_minutos", 0),
                    "descontable_minutos": item["descontable_minutos"],
                    "excedido": item["excedido"],
                }
                for item in tnc_by_operator.get(legajo, [])
                if prev["fh_dt"] <= item["fh_dt"] <= row["fh_dt"]
            ]
            tnc_total_minutos = round(sum(item["minutos"] for item in tnc_items), 1)
            tnc_descontable_minutos = round(sum(item["descontable_minutos"] for item in tnc_items), 1)
            tnc_descripciones = [item["descripcion"] for item in tnc_items]

            if pedido_cambio or pallet_cambio:
                umbral = _picking_idle_threshold_minutes(
                    pedido_cambio,
                    pallet_cambio,
                    almacen_cambio,
                    transporte_pallets=transporte_pallets,
                    pedido_threshold=pedido_threshold,
                    pallet_threshold=pallet_threshold,
                    almacen_threshold=almacen_threshold,
                    transporte_extra=transporte_extra,
                )
                exceso_bruto = round(minutos - umbral, 1)
                exceso_neto = round(max(exceso_bruto - tnc_descontable_minutos, 0), 1)
                if exceso_neto > 0:
                    cambios = []
                    if pedido_cambio:
                        cambios.append("Pedido")
                    if pallet_cambio:
                        cambios.append("Pallet")
                    if almacen_cambio:
                        cambios.append("Almacen")
                    operators_with_case.add(legajo)
                    cases.append(
                        {
                            "copecrea": legajo,
                            "operario": row["operario"] or prev["operario"] or legajo,
                            "desde": prev["fh_movimiento"],
                            "hasta": row["fh_movimiento"],
                            "minutos": minutos,
                            "umbral_minutos": umbral,
                            "exceso_bruto_minutos": exceso_bruto,
                            "exceso_minutos": exceso_neto,
                            "tnc_descontable_minutos": tnc_descontable_minutos,
                            "cambio": " + ".join(cambios),
                            "pedido_anterior": prev["pedido"],
                            "pedido_nuevo": row["pedido"],
                            "pallet_anterior": prev["pallet"],
                            "pallet_nuevo": row["pallet"],
                            "almacen_anterior": prev["almacen"],
                            "almacen_nuevo": row["almacen"],
                            "almacen_cambio": almacen_cambio,
                            "operaciones_intermedias": sorted(set(operaciones_intermedias)),
                            "tnc_items": tnc_items,
                            "tnc_total_minutos": tnc_total_minutos,
                            "tnc_resumen": (
                                "Sin TNC"
                                if not tnc_items
                                else f"{tnc_descripciones[0]} {tnc_total_minutos:g}/{tnc_items[0].get('grupo_diario_tope', tnc_items[0]['tope']):g} min dia"
                                if len(set(tnc_descripciones)) == 1 and tnc_items[0].get("grupo_diario_tope", tnc_items[0]["tope"]) > 0
                                else f"{tnc_descripciones[0]} {tnc_total_minutos:g} min"
                                if len(set(tnc_descripciones)) == 1
                                else f"{len(tnc_items)} TNC - {tnc_total_minutos:g} min"
                            ),
                            "acciones_tramo": [
                                {
                                    "tipo": "movimiento",
                                    "fecha_hora": item["fh_movimiento"],
                                    "operacion": item["operacion"],
                                    "pedido": item["pedido"],
                                    "pallet": item["pallet"],
                                    "almacen": item["almacen"],
                                }
                                for item in [prev, *intermedias, row]
                            ] + [
                                {
                                    "tipo": "tnc",
                                    "fecha_hora": item["fecha_hora"],
                                    "operacion": f"TNC - {item['descripcion']}",
                                    "pedido": "",
                                    "pallet": "",
                                    "almacen": "",
                                    "minutos": item["minutos"],
                                    "tope": item["tope"],
                                }
                                for item in tnc_items
                            ],
                            "intermedias_count": len(intermedias),
                            "transporte_pallets": transporte_pallets,
                            "contexto": (
                                "Transporte de pallets contemplado"
                                if transporte_pallets
                                else "Con operaciones intermedias"
                                if intermedias
                                else "Sin actividad intermedia registrada"
                            ),
                            "severidad": _picking_idle_severity(
                                minutos,
                                round(umbral + tnc_descontable_minutos, 1),
                                almacen_cambio,
                                len(intermedias),
                                transporte_pallets=transporte_pallets,
                            ),
                        }
                    )

            prev_pick_index = current_index

    cases.sort(key=lambda item: (-item["exceso_minutos"], -item["minutos"], item["copecrea"]))
    return {
        "fecha": fecha,
        "turno": _turn_label(turno_key),
        "turno_key": turno_key,
        "fecha_desde": fecha_desde,
        "fecha_hasta": fecha_hasta,
        "rows": cases,
        "summary": {
            "movimientos_total": len(normalized),
            "pickings_total": sum(1 for item in normalized if item["operacion"] == "PICKING"),
            "casos_total": len(cases),
            "casos_altos": sum(1 for item in cases if item["severidad"] == "alta"),
            "casos_mismo_almacen": sum(1 for item in cases if not item["almacen_cambio"]),
            "casos_sin_intermedias": sum(1 for item in cases if item["intermedias_count"] == 0),
            "operarios_afectados": len(operators_with_case),
            **warehouse_crossings["summary"],
            "source_name": "oracle_productiva",
        },
        "almacen_crossings": warehouse_crossings,
        "filters": {
            "almacenes": sorted({item["almacen_anterior"] for item in cases} | {item["almacen_nuevo"] for item in cases}),
            "severidades": ["alta", "media", "baja", "info"],
        },
        "thresholds": {
            "cambio_pedido_mismo_almacen": pedido_threshold,
            "cambio_pallet_mismo_almacen": pallet_threshold,
            "cambio_almacen": almacen_threshold,
            "transporte_pallets_extra": transporte_extra,
        },
    }


def _build_turno_evaluacion_ia_context(evaluacion: dict[str, Any]) -> str:
    return "\n".join(
        [
            "EVALUACION DE TURNO CERRADO",
            f"Contexto: {json.dumps({k: evaluacion.get(k) for k in ['fecha', 'turno', 'turno_key', 'estado']}, ensure_ascii=False)}",
            f"Turno actual: {json.dumps(evaluacion.get('current', {}), ensure_ascii=False)}",
            f"Historico comparable: {json.dumps(evaluacion.get('baseline', {}), ensure_ascii=False)}",
            f"Comparaciones: {json.dumps(evaluacion.get('comparisons', {}), ensure_ascii=False)}",
            f"Factores calculados: {json.dumps(evaluacion.get('factors', []), ensure_ascii=False)}",
            f"Notas: {json.dumps(evaluacion.get('notes', []), ensure_ascii=False)}",
        ]
    )


async def _get_cached_productividad_online_rows(fecha: str, turno_key: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT r.*
            FROM productividad_online_cache_rows r
            JOIN productividad_online_cache_runs run
              ON run.cache_run_id = r.cache_run_id
            WHERE run.fecha = ? AND run.turno_key = ?
            ORDER BY r.fh_movimiento, r.copecrea, r.operacion
            """,
            (fecha, turno_key),
        ) as cur:
            async for row in cur:
                rows.append(
                    {
                        "ALMACEN": row["almacen"],
                        "COPECREA": row["copecrea"],
                        "OPERARIO": row["operario"],
                        "OPERACION": row["operacion"],
                        "FH_MOVIMIENTO": row["fh_movimiento"],
                        "ZONA_ORIGEN": row["zona_origen"],
                        "UBIC_ORIGEN": row["ubic_origen"],
                        "NRO_PALLET": row["nro_pallet"],
                        "CANTIDAD": row["cantidad"],
                        "PESO": row["peso"],
                    }
                )
    return rows


async def _get_productividad_online_cache_run(fecha: str, turno_key: str) -> aiosqlite.Row | None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT *
            FROM productividad_online_cache_runs
            WHERE fecha = ? AND turno_key = ?
            LIMIT 1
            """,
            (fecha, turno_key),
        ) as cur:
            return await cur.fetchone()


def _online_row_value(row: dict[str, Any], *keys: str, default: Any = "") -> Any:
    for key in keys:
        if key in row and row.get(key) is not None:
            return row.get(key)
        upper = key.upper()
        if upper in row and row.get(upper) is not None:
            return row.get(upper)
        lower = key.lower()
        if lower in row and row.get(lower) is not None:
            return row.get(lower)
    return default


def _summarize_online_detail_rows(
    rows: list[dict[str, Any]],
    *,
    allowed_operations: set[str] | None,
    fecha: str,
    turno_key: str,
    turno_label: str,
    fecha_desde: str,
    fecha_hasta: str,
) -> dict[str, Any]:
    operarios = set()
    operaciones: dict[str, dict[str, Any]] = {}
    almacenes = set()
    movimientos = 0
    bultos = 0.0
    peso = 0.0
    first_dt: datetime | None = None
    last_dt: datetime | None = None
    for row in rows:
        operacion = _normalize_operacion_name(_safe_str(_online_row_value(row, "operacion"), ""))
        if allowed_operations and operacion not in allowed_operations:
            continue
        movimientos += 1
        cantidad = _safe_float(_online_row_value(row, "cantidad", default=0))
        peso_row = _safe_float(_online_row_value(row, "peso", default=0))
        bultos += cantidad
        peso += peso_row
        legajo = _safe_str(_online_row_value(row, "copecrea"), "")
        if legajo:
            operarios.add(legajo)
        almacen = _safe_str(_online_row_value(row, "almacen"), "SIN MAPEAR")
        almacenes.add(almacen)
        op = operaciones.setdefault(operacion or "SIN OPERACION", {"operacion": operacion or "SIN OPERACION", "movimientos": 0, "bultos": 0.0, "peso": 0.0})
        op["movimientos"] += 1
        op["bultos"] += cantidad
        op["peso"] += peso_row
        fh_text = str(_online_row_value(row, "fh_movimiento", default="") or "")
        if fh_text:
            try:
                fh_dt = _parse_dt(fh_text.replace("T", " ")[:19], "fh_movimiento")
                first_dt = fh_dt if first_dt is None or fh_dt < first_dt else first_dt
                last_dt = fh_dt if last_dt is None or fh_dt > last_dt else last_dt
            except HTTPException:
                pass
    try:
        range_hours = max((_parse_dt(fecha_hasta, "fecha_hasta") - _parse_dt(fecha_desde, "fecha_desde")).total_seconds() / 3600, 0.01)
    except HTTPException:
        range_hours = 1.0
    active_hours = max(((last_dt - first_dt).total_seconds() / 3600), 0.0) if first_dt and last_dt else 0.0
    operarios_count = len(operarios)
    op_list = sorted(
        [
            {
                **item,
                "bultos_pct": round((item["bultos"] / bultos * 100), 1) if bultos else 0.0,
            }
            for item in operaciones.values()
        ],
        key=lambda item: item["bultos"],
        reverse=True,
    )
    return {
        "fecha": fecha,
        "turno_key": turno_key,
        "turno_label": turno_label,
        "fecha_desde": fecha_desde,
        "fecha_hasta": fecha_hasta,
        "movimientos": movimientos,
        "bultos": round(bultos, 2),
        "peso": round(peso, 2),
        "operarios": operarios_count,
        "almacenes": len(almacenes),
        "operaciones": len(operaciones),
        "bultos_hora_turno": round(bultos / range_hours, 2) if range_hours else 0.0,
        "movimientos_hora_turno": round(movimientos / range_hours, 2) if range_hours else 0.0,
        "kg_hora_turno": round(peso / range_hours, 2) if range_hours else 0.0,
        "bultos_por_operario": round(bultos / operarios_count, 2) if operarios_count else 0.0,
        "bultos_por_linea": round(bultos / movimientos, 2) if movimientos else 0.0,
        "kg_por_movimiento": round(peso / movimientos, 2) if movimientos else 0.0,
        "horas_rango": round(range_hours, 2),
        "horas_actividad_observada": round(active_hours, 2),
        "mix_operaciones": op_list[:8],
    }


def _historical_baseline(metrics: list[dict[str, Any]]) -> dict[str, Any]:
    numeric_keys = [
        "movimientos",
        "bultos",
        "peso",
        "operarios",
        "bultos_hora_turno",
        "movimientos_hora_turno",
        "kg_hora_turno",
        "bultos_por_operario",
        "bultos_por_linea",
        "kg_por_movimiento",
    ]
    baseline: dict[str, Any] = {"turnos": len(metrics)}
    for key in numeric_keys:
        values = [float(item.get(key) or 0) for item in metrics if item.get(key) is not None]
        baseline[key] = round(statistics.mean(values), 2) if values else 0.0
    baseline["fechas"] = [item.get("fecha") for item in metrics if item.get("fecha")]
    return baseline


def _pct_delta(actual: float, base: float) -> float | None:
    if base == 0:
        return None
    return round((actual - base) / abs(base) * 100, 1)


def _build_turno_evaluation_payload(current: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    comparisons = {}
    for key in [
        "bultos_hora_turno",
        "movimientos_hora_turno",
        "kg_hora_turno",
        "operarios",
        "bultos_por_linea",
        "kg_por_movimiento",
        "bultos_por_operario",
    ]:
        comparisons[key] = {
            "actual": current.get(key, 0),
            "historico": baseline.get(key, 0),
            "delta_pct": _pct_delta(float(current.get(key) or 0), float(baseline.get(key) or 0)),
        }
    main_delta = comparisons["bultos_hora_turno"]["delta_pct"]
    if baseline.get("turnos", 0) < 3:
        estado = "sin_base"
    elif main_delta is None or abs(main_delta) < 5:
        estado = "similar"
    elif main_delta > 0:
        estado = "mejor"
    else:
        estado = "peor"
    factor_defs = [
        ("bultos_por_linea", "Consolidacion", True),
        ("kg_por_movimiento", "Peso por movimiento", False),
        ("operarios", "Dotacion registrada", True),
        ("bultos_por_operario", "Bultos por operario", True),
        ("movimientos_hora_turno", "Movimientos por hora", True),
    ]
    factors = []
    for key, label, higher_is_positive in factor_defs:
        delta = comparisons[key]["delta_pct"]
        if delta is None:
            impact = "neutro"
        elif abs(delta) < 5:
            impact = "neutro"
        elif (delta > 0 and higher_is_positive) or (delta < 0 and not higher_is_positive):
            impact = "positivo"
        else:
            impact = "negativo"
        factors.append(
            {
                "key": key,
                "nombre": label,
                "impacto": impact,
                "actual": comparisons[key]["actual"],
                "historico": comparisons[key]["historico"],
                "delta_pct": delta,
            }
        )
    return {
        "fecha": current.get("fecha"),
        "turno": current.get("turno_label"),
        "turno_key": current.get("turno_key"),
        "fecha_desde": current.get("fecha_desde"),
        "fecha_hasta": current.get("fecha_hasta"),
        "estado": estado,
        "current": current,
        "baseline": baseline,
        "comparisons": comparisons,
        "factors": factors,
        "notes": [
            "La comparacion usa turnos cerrados del mismo turno ya guardados en cache local.",
            "El backend calcula las diferencias; la IA solo explica causas probables con esos datos.",
        ],
    }


async def _get_online_historical_metrics(fecha: str, turno_key: str, allowed_operations: set[str] | None, limit: int = 12) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH, timeout=SQLITE_BUSY_TIMEOUT_SECONDS) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT cache_run_id, fecha, turno_key, turno_label, fecha_desde, fecha_hasta
            FROM productividad_online_cache_runs
            WHERE turno_key = ? AND fecha < ?
            ORDER BY fecha DESC
            LIMIT ?
            """,
            (turno_key, fecha, limit),
        ) as cur:
            runs = await cur.fetchall()
        metrics = []
        for run in runs:
            async with db.execute(
                """
                SELECT *
                FROM productividad_online_cache_rows
                WHERE cache_run_id = ?
                """,
                (run["cache_run_id"],),
            ) as cur:
                rows = [dict(row) async for row in cur]
            if rows:
                metrics.append(
                    _summarize_online_detail_rows(
                        rows,
                        allowed_operations=allowed_operations,
                        fecha=run["fecha"],
                        turno_key=run["turno_key"],
                        turno_label=run["turno_label"],
                        fecha_desde=run["fecha_desde"],
                        fecha_hasta=run["fecha_hasta"],
                    )
                )
        return metrics


async def _update_online_cache_evaluation(fecha: str, turno_key: str, evaluation: dict[str, Any]) -> None:
    evaluation_hash = _hash_payload(evaluation)
    async with _SQLITE_WRITE_LOCK:
      async with aiosqlite.connect(DB_PATH, timeout=SQLITE_BUSY_TIMEOUT_SECONDS) as db:
        await db.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        await db.execute(
            """
            UPDATE productividad_online_cache_runs
            SET evaluacion_json = ?,
                evaluacion_hash = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE fecha = ? AND turno_key = ?
            """,
            (_canonical_json(evaluation), evaluation_hash, fecha, turno_key),
        )
        await db.commit()


async def _update_online_cache_ia(
    *,
    fecha: str,
    turno_key: str,
    provider: str,
    model_used: str,
    summary_hash: str,
    ia_payload: dict[str, Any],
) -> None:
    async with _SQLITE_WRITE_LOCK:
      async with aiosqlite.connect(DB_PATH, timeout=SQLITE_BUSY_TIMEOUT_SECONDS) as db:
        await db.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        await db.execute(
            """
            UPDATE productividad_online_cache_runs
            SET ia_provider = ?,
                ia_model = ?,
                ia_prompt_version = ?,
                ia_summary_hash = ?,
                ia_json = ?,
                ia_generated_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE fecha = ? AND turno_key = ?
            """,
            (
                provider,
                model_used,
                TURNO_EVALUACION_IA_PROMPT_VERSION,
                summary_hash,
                _canonical_json(ia_payload),
                fecha,
                turno_key,
            ),
        )
        await db.commit()


async def _store_cached_productividad_online_rows(
    *,
    fecha: str,
    turno_key: str,
    turno_label: str,
    fecha_desde: str,
    fecha_hasta: str,
    rows: list[dict[str, Any]],
) -> int:
    async with _SQLITE_WRITE_LOCK:
      async with aiosqlite.connect(DB_PATH, timeout=SQLITE_BUSY_TIMEOUT_SECONDS) as db:
        await db.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        await db.execute("PRAGMA foreign_keys = ON")
        existing = await db.execute(
            "SELECT cache_run_id FROM productividad_online_cache_runs WHERE fecha = ? AND turno_key = ?",
            (fecha, turno_key),
        )
        existing_row = await existing.fetchone()
        if existing_row:
            cache_run_id = existing_row[0]
            await db.execute(
                "DELETE FROM productividad_online_cache_rows WHERE cache_run_id = ?",
                (cache_run_id,),
            )
            await db.execute(
                """
                UPDATE productividad_online_cache_runs
                SET turno_label = ?,
                    fecha_desde = ?,
                    fecha_hasta = ?,
                    source_rows_count = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE cache_run_id = ?
                """,
                (turno_label, fecha_desde, fecha_hasta, len(rows), cache_run_id),
            )
        else:
            cursor = await db.execute(
                """
                INSERT INTO productividad_online_cache_runs (
                    fecha, turno_key, turno_label, fecha_desde, fecha_hasta, source_rows_count
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (fecha, turno_key, turno_label, fecha_desde, fecha_hasta, len(rows)),
            )
            cache_run_id = cursor.lastrowid

        payload = []
        for row in rows:
            fh_movimiento = str(row.get("FH_MOVIMIENTO") or "")
            copecrea = _safe_str(row.get("COPECREA"), "")
            operacion = _normalize_operacion_name(_safe_str(row.get("OPERACION"), ""))
            nro_pallet = _safe_str(row.get("NRO_PALLET"), "")
            cantidad = _safe_float(row.get("CANTIDAD"))
            payload.append(
                (
                    _online_cache_row_uid(fecha, turno_key, fh_movimiento, copecrea, operacion, nro_pallet, cantidad),
                    cache_run_id,
                    fecha,
                    turno_key,
                    fh_movimiento,
                    copecrea,
                    _safe_str(row.get("OPERARIO"), ""),
                    operacion,
                    _safe_str(row.get("ALMACEN"), "SIN MAPEAR"),
                    _safe_str(row.get("ZONA_ORIGEN"), ""),
                    _safe_str(row.get("UBIC_ORIGEN"), ""),
                    nro_pallet,
                    cantidad,
                    _safe_float(row.get("PESO")),
                )
            )
        await db.executemany(
            """
            INSERT OR REPLACE INTO productividad_online_cache_rows (
                row_uid, cache_run_id, fecha, turno_key, fh_movimiento, copecrea, operario,
                operacion, almacen, zona_origen, ubic_origen, nro_pallet, cantidad, peso
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            payload,
        )
        await db.commit()
    return len(payload)


async def _load_ubicaciones_oracle_map() -> dict[str, dict[str, Any]]:
    mapping: dict[str, dict[str, Any]] = {}
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT
                ubicacion_codigo,
                czonalma,
                cpasillo,
                chuecopa,
                nnivelal,
                nposlarg,
                xsitubic,
                xtipsubi,
                crotacio
            FROM ubicaciones_oracle
            """
        ) as cur:
            async for row in cur:
                item = dict(row)
                codigo = _safe_str(item.get("ubicacion_codigo"), "")
                if codigo and codigo not in mapping:
                    mapping[codigo] = item
    return mapping


async def _load_picking_ubicaciones_hist_order() -> dict[str, int]:
    mapping: dict[str, int] = {}
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT ubicacion_codigo, orden_teorico
            FROM picking_ubicaciones_hist
            WHERE ubicacion_codigo IS NOT NULL
            """
        ) as cur:
            async for codigo, orden in cur:
                key = _safe_str(codigo, "")
                if key:
                    mapping[key] = int(orden or 0)
    return mapping


def _build_picking_row_difficulty(
    *,
    cantidad: float,
    peso: float,
    location_changed: bool,
    zone_changed: bool,
    passillo_changed: bool,
) -> float:
    difficulty = 1.0
    difficulty += min(max(cantidad, 0.0), 20.0) * 0.08
    difficulty += min(max(peso, 0.0), 80.0) * 0.03
    if location_changed:
        difficulty += 0.50
    if passillo_changed:
        difficulty += 0.35
    if zone_changed:
        difficulty += 0.75
    return round(difficulty, 4)


async def build_picking_base_analysis(fecha: str, turno: str, force_refresh: bool = False) -> dict[str, Any]:
    turno_key, fecha_desde, fecha_hasta = _turn_range_for_date(fecha, turno)
    turno_finalizado = _turn_finished(fecha_hasta)
    cached_run = await _get_picking_cache_run_row(fecha, turno_key) if turno_finalizado else None
    if cached_run and not await _picking_cache_is_complete_for_closed_turn(cached_run, fecha_hasta):
        cached_run = None
    detail_rows = await _get_cached_picking_analysis_rows(fecha, turno_key) if cached_run else []
    source_name = "sqlite_cache" if cached_run else "oracle_productiva"
    if not cached_run:
        detail_rows = await asyncio.to_thread(
            query_productive_db_picking_analysis_detail,
            fecha_desde,
            fecha_hasta,
        )
        await _store_cached_picking_analysis_rows(
            fecha=fecha,
            turno_key=turno_key,
            turno_label=_turn_label(turno_key),
            fecha_desde=fecha_desde,
            fecha_hasta=fecha_hasta,
            rows=detail_rows,
            source_name="oracle_productiva",
        )
    ubicaciones_map = await _load_ubicaciones_oracle_map()
    ubicaciones_hist_order = await _load_picking_ubicaciones_hist_order()

    operarios: dict[str, dict[str, Any]] = {}
    almacenes = set()
    zonas = set()
    total_cantidad = 0.0
    total_peso = 0.0
    total_saltos = 0.0
    total_saltos_fallback = 0.0
    total_saltos_hist_conf = 0
    total_saltos_hist_missing = 0
    total_cambios_ubicacion = 0
    total_dificultad = 0.0
    detail_normalized = []

    for raw in detail_rows:
        legajo = _safe_str(raw.get("COPECREA"), "Sin legajo")
        nombre = _safe_str(raw.get("OPERARIO"), legajo)
        fh_text = str(raw.get("FH_MOVIMIENTO") or "")
        fh_dt = _parse_dt(fh_text.replace("T", " ")[:19], "fh_movimiento") if fh_text else None
        zona_origen = _safe_str(raw.get("ZONA_ORIGEN"), "SIN DATO")
        ubic_origen = _safe_str(raw.get("UBIC_ORIGEN"), "")
        almacen = _safe_str(raw.get("ALMACEN"), "SIN MAPEAR")
        pallet = _safe_str(raw.get("NRO_PALLET"), "")
        cantidad = round(_safe_float(raw.get("CANTIDAD")), 2)
        peso = round(_safe_float(raw.get("PESO")), 2)

        parsed_ubic = _parse_ubic_origen(ubic_origen)
        ubic_meta = ubicaciones_map.get(ubic_origen, {})
        cpasillo = _safe_str(ubic_meta.get("cpasillo"), parsed_ubic[0] if parsed_ubic else "")
        chuecopa = ubic_meta.get("chuecopa", parsed_ubic[1] if parsed_ubic else None)
        nposlarg = ubic_meta.get("nposlarg", parsed_ubic[2] if parsed_ubic else None)

        current = operarios.get(legajo)
        if not current:
            current = {
                "copecrea": legajo,
                "operario": nombre,
                "lineas": 0,
                "cantidad_total": 0.0,
                "peso_total": 0.0,
                "pallets": set(),
                "seg_total": 0.0,
                "prev_dt": None,
                "prev_ubic": "",
                "prev_ubic_order": None,
                "prev_zona": "",
                "prev_pasillo": "",
                "saltos_recorrido": 0.0,
                "saltos_recorrido_fallback": 0.0,
                "saltos_hist_confiables": 0,
                "saltos_hist_sin_mapa": 0,
                "distancia_estimada_m": 0.0,
                "cambios_ubicacion": 0,
                "dificultad_total": 0.0,
                "almacenes": defaultdict(int),
                "zonas": defaultdict(int),
                "pasillos": defaultdict(int),
                "primer_mov_dt": fh_dt,
                "ultimo_mov_dt": fh_dt,
                "detail_rows": [],
            }
            operarios[legajo] = current

        location_changed = bool(current["prev_ubic"] and ubic_origen and current["prev_ubic"] != ubic_origen)
        zone_changed = bool(current["prev_zona"] and zona_origen and current["prev_zona"] != zona_origen)
        passillo_changed = bool(current["prev_pasillo"] and cpasillo and current["prev_pasillo"] != cpasillo)
        ubic_order = ubicaciones_hist_order.get(ubic_origen)
        prev_ubic_order = current.get("prev_ubic_order")
        saltos_fallback = 1.0 if location_changed else 0.0
        saltos_hist_confiable = False
        if location_changed and prev_ubic_order is not None and ubic_order is not None:
            saltos_recorrido = float(abs(int(ubic_order) - int(prev_ubic_order)))
            saltos_hist_confiable = True
        else:
            saltos_recorrido = saltos_fallback
        difficulty = _build_picking_row_difficulty(
            cantidad=cantidad,
            peso=peso,
            location_changed=location_changed,
            zone_changed=zone_changed,
            passillo_changed=passillo_changed,
        )

        current["lineas"] += 1
        current["cantidad_total"] += cantidad
        current["peso_total"] += peso
        current["saltos_recorrido"] += saltos_recorrido
        current["saltos_recorrido_fallback"] += saltos_fallback
        current["distancia_estimada_m"] += saltos_recorrido
        if location_changed:
            if saltos_hist_confiable:
                current["saltos_hist_confiables"] += 1
            else:
                current["saltos_hist_sin_mapa"] += 1
        current["dificultad_total"] += difficulty
        current["almacenes"][almacen] += 1
        current["zonas"][zona_origen] += 1
        if cpasillo:
            current["pasillos"][cpasillo] += 1
        if location_changed:
            current["cambios_ubicacion"] += 1
        if pallet:
            current["pallets"].add(pallet)
        if fh_dt:
            if not current["primer_mov_dt"] or fh_dt < current["primer_mov_dt"]:
                current["primer_mov_dt"] = fh_dt
            if not current["ultimo_mov_dt"] or fh_dt > current["ultimo_mov_dt"]:
                current["ultimo_mov_dt"] = fh_dt
            if current["prev_dt"] is not None:
                current["seg_total"] += max((fh_dt - current["prev_dt"]).total_seconds(), 0.0)
            current["prev_dt"] = fh_dt
        current["prev_ubic"] = ubic_origen or current["prev_ubic"]
        current["prev_ubic_order"] = ubic_order if ubic_order is not None else current["prev_ubic_order"]
        current["prev_zona"] = zona_origen or current["prev_zona"]
        current["prev_pasillo"] = cpasillo or current["prev_pasillo"]

        detail_item = {
            "copecrea": legajo,
            "operario": nombre,
            "fh_movimiento": fh_text,
            "almacen": almacen,
            "zona_origen": zona_origen,
            "ubic_origen": ubic_origen,
            "cpasillo": cpasillo,
            "chuecopa": chuecopa,
            "nposlarg": nposlarg,
            "nro_pallet": pallet,
            "cantidad": cantidad,
            "peso": peso,
            "saltos_recorrido": saltos_recorrido,
            "saltos_recorrido_fallback": saltos_fallback,
            "saltos_hist_confiable": saltos_hist_confiable,
            "orden_ubicacion_teorico": ubic_order,
            "distancia_estimada_m": saltos_recorrido,
            "dificultad_fila": difficulty,
        }
        current["detail_rows"].append(detail_item)
        detail_normalized.append(detail_item)

        almacenes.add(almacen)
        zonas.add(zona_origen)
        total_cantidad += cantidad
        total_peso += peso
        total_saltos += saltos_recorrido
        total_saltos_fallback += saltos_fallback
        if location_changed:
            total_cambios_ubicacion += 1
            if saltos_hist_confiable:
                total_saltos_hist_conf += 1
            else:
                total_saltos_hist_missing += 1
        total_dificultad += difficulty

    rows = []
    difficulty_indexes = []
    cantidad_horas = []
    bultos_por_linea_values = []
    for current in operarios.values():
        hs_totales = round(current["seg_total"] / 3600, 2) if current["seg_total"] > 0 else 0.0
        cantidad_hora = round(current["cantidad_total"] / hs_totales, 2) if hs_totales > 0 else 0.0
        kg_hora = round(current["peso_total"] / hs_totales, 2) if hs_totales > 0 else 0.0
        dificultad_promedio = round(current["dificultad_total"] / max(current["lineas"], 1), 2)
        bultos_por_linea = round(current["cantidad_total"] / max(current["lineas"], 1), 2)
        difficulty_indexes.append(dificultad_promedio)
        cantidad_horas.append(cantidad_hora)
        bultos_por_linea_values.append(bultos_por_linea)
        rows.append(
            {
                "copecrea": current["copecrea"],
                "operario": current["operario"],
                "almacen_principal": _counter_top(current["almacenes"], "SIN MAPEAR"),
                "zona_principal": _counter_top(current["zonas"], "SIN DATO"),
                "pasillo_principal": _counter_top(current["pasillos"], "SIN DATO"),
                "primer_mov": current["primer_mov_dt"].strftime("%Y-%m-%d %H:%M:%S") if current["primer_mov_dt"] else "",
                "ultimo_mov": current["ultimo_mov_dt"].strftime("%Y-%m-%d %H:%M:%S") if current["ultimo_mov_dt"] else "",
                "lineas": current["lineas"],
                "cantidad_total": round(current["cantidad_total"], 2),
                "bultos_por_linea": bultos_por_linea,
                "peso_total": round(current["peso_total"], 2),
                "pallets_distintos": len(current["pallets"]),
                "hs_totales": hs_totales,
                "cantidad_hora": cantidad_hora,
                "kg_hora": kg_hora,
                "saltos_recorrido": round(current["saltos_recorrido"], 2),
                "saltos_recorrido_fallback": round(current["saltos_recorrido_fallback"], 2),
                "saltos_hist_confiables": current["saltos_hist_confiables"],
                "saltos_hist_sin_mapa": current["saltos_hist_sin_mapa"],
                "distancia_estimada_m": round(current["saltos_recorrido"], 2),
                "cambios_ubicacion": current["cambios_ubicacion"],
                "dificultad_total": round(current["dificultad_total"], 2),
                "indice_dificultad": dificultad_promedio,
            }
        )

    avg_difficulty = statistics.mean(difficulty_indexes) if difficulty_indexes else 1.0
    avg_cantidad_hora = statistics.mean(cantidad_horas) if cantidad_horas else 0.0
    avg_bultos_por_linea = statistics.mean(bultos_por_linea_values) if bultos_por_linea_values else 1.0

    for row in rows:
        factor_dificultad = _clamp((row["indice_dificultad"] / avg_difficulty) if avg_difficulty > 0 else 1.0, 0.75, 1.35)
        factor_consolidacion = _clamp((avg_bultos_por_linea / row["bultos_por_linea"]) if row["bultos_por_linea"] > 0 else 1.0, 0.75, 1.35)
        productividad_ajustada = round(row["cantidad_hora"] * factor_dificultad * factor_consolidacion, 2)
        suerte_dificultad_pct = round(((avg_difficulty - row["indice_dificultad"]) / avg_difficulty) * 100, 2) if avg_difficulty > 0 else 0.0
        suerte_consolidacion_pct = round(((row["bultos_por_linea"] - avg_bultos_por_linea) / avg_bultos_por_linea) * 100, 2) if avg_bultos_por_linea > 0 else 0.0
        suerte_asignacion_pct = round(suerte_dificultad_pct + suerte_consolidacion_pct, 2)
        row["factor_dificultad"] = round(factor_dificultad, 3)
        row["factor_consolidacion"] = round(factor_consolidacion, 3)
        row["productividad_ajustada"] = productividad_ajustada
        row["suerte_dificultad_pct"] = suerte_dificultad_pct
        row["suerte_consolidacion_pct"] = suerte_consolidacion_pct
        row["suerte_asignacion_pct"] = suerte_asignacion_pct
        row["gap_vs_promedio_bruto_pct"] = round(((row["cantidad_hora"] - avg_cantidad_hora) / avg_cantidad_hora) * 100, 2) if avg_cantidad_hora > 0 else 0.0
        row["gap_vs_promedio_ajustado_pct"] = round(((productividad_ajustada - avg_cantidad_hora) / avg_cantidad_hora) * 100, 2) if avg_cantidad_hora > 0 else 0.0
        if suerte_asignacion_pct >= 10:
            row["lectura_suerte"] = "Asignacion relativamente facil"
        elif suerte_asignacion_pct <= -10:
            row["lectura_suerte"] = "Asignacion relativamente dificil"
        else:
            row["lectura_suerte"] = "Asignacion equilibrada"

    rows.sort(
        key=lambda item: (
            -item["productividad_ajustada"],
            -item["cantidad_hora"],
            item["operario"],
        )
    )
    for idx, row in enumerate(rows, start=1):
        row["ranking_ajustado"] = idx

    rows_bruto = sorted(rows, key=lambda item: (-item["cantidad_hora"], item["operario"]))
    ranking_bruto = {row["copecrea"]: idx for idx, row in enumerate(rows_bruto, start=1)}
    for row in rows:
        row["ranking_bruto"] = ranking_bruto.get(row["copecrea"], 0)
        row["delta_ranking"] = row["ranking_bruto"] - row["ranking_ajustado"]

    inequidad = []
    for row in sorted(rows, key=lambda item: item["suerte_asignacion_pct"]):
        if row["suerte_asignacion_pct"] <= -12:
            inequidad.append(
                {
                    "tipo": "dificultad_alta",
                    "operario": row["operario"],
                    "copecrea": row["copecrea"],
                    "zona_principal": row["zona_principal"],
                    "indice_dificultad": row["indice_dificultad"],
                    "suerte_asignacion_pct": row["suerte_asignacion_pct"],
                }
            )
    for row in sorted(rows, key=lambda item: item["suerte_asignacion_pct"], reverse=True):
        if row["suerte_asignacion_pct"] >= 12:
            inequidad.append(
                {
                    "tipo": "dificultad_baja",
                    "operario": row["operario"],
                    "copecrea": row["copecrea"],
                    "zona_principal": row["zona_principal"],
                    "indice_dificultad": row["indice_dificultad"],
                    "suerte_asignacion_pct": row["suerte_asignacion_pct"],
                }
            )
    inequidad = inequidad[:8]

    comparaciones = []
    for i, left in enumerate(rows):
        for right in rows[i + 1:]:
            if left["zona_principal"] != right["zona_principal"]:
                continue
            max_difficulty = max(left["indice_dificultad"], right["indice_dificultad"], 0.01)
            difficulty_gap_pct = abs(left["indice_dificultad"] - right["indice_dificultad"]) / max_difficulty * 100
            if difficulty_gap_pct > 12:
                continue
            cantidad_gap_pct = abs(left["cantidad_hora"] - right["cantidad_hora"]) / max(max(left["cantidad_hora"], right["cantidad_hora"]), 0.01) * 100
            if cantidad_gap_pct < 25:
                continue
            comparaciones.append(
                {
                    "zona_principal": left["zona_principal"],
                    "operario_a": left["operario"],
                    "operario_b": right["operario"],
                    "cantidad_hora_a": left["cantidad_hora"],
                    "cantidad_hora_b": right["cantidad_hora"],
                    "productividad_ajustada_a": left["productividad_ajustada"],
                    "productividad_ajustada_b": right["productividad_ajustada"],
                    "indice_dificultad_a": left["indice_dificultad"],
                    "indice_dificultad_b": right["indice_dificultad"],
                    "brecha_productividad_pct": round(cantidad_gap_pct, 2),
                }
            )
    comparaciones.sort(key=lambda item: item["brecha_productividad_pct"], reverse=True)

    explanation = {
        "metrica_principal": "cantidad/hora",
        "supuestos": [
            "Cada fila de Picking se toma como una accion registrada.",
            "Los saltos de recorrido usan el orden teorico de picking_ubicaciones_hist cuando ambas ubicaciones existen en el mapa empirico.",
            "Si alguna ubicacion no existe en el mapa empirico, se usa el fallback conservador anterior: 1 salto por cambio de ubicacion.",
            "El orden teorico inicial sale de ubicaciones completas historicas ordenadas por codigo; no son metros fisicos ni una confirmacion definitiva del sentido real de pasillo.",
            "La productividad ajustada toma la cantidad/hora y la normaliza por la dificultad promedio asignada.",
            "Mas bultos por linea se interpreta como mejor consolidacion de la asignacion: una parada resuelve mas bultos.",
            "La suerte de asignacion es relativa al promedio del turno consultado.",
            "Los coeficientes 0.08 para cantidad y 0.03 para peso son ponderaciones heuristicas iniciales del V0; no representan todavia una calibracion estadistica cerrada del negocio.",
        ],
        "formulas": [
            "Cantidad/hora = cantidad_total / horas_activas.",
            "Horas activas = suma de diferencias entre movimientos consecutivos del mismo operario.",
            "Saltos teoricos = ABS(orden_ubicacion_actual - orden_ubicacion_anterior) cuando ambas ubicaciones existen en picking_ubicaciones_hist.",
            "Dificultad fila = 1 + (cantidad * 0.08) + (peso * 0.03) + bonos por cambio de ubicacion/pasillo/zona.",
            "Indice de dificultad = dificultad_total / lineas.",
            "Bultos por linea = cantidad_total / lineas.",
            "Factor consolidacion = bultos_por_linea_promedio_turno / bultos_por_linea_operario, acotado entre 0.75 y 1.35.",
            "Productividad ajustada = cantidad/hora * factor_dificultad * factor_consolidacion.",
            "Suerte dificultad % = (dificultad_promedio_turno - dificultad_operario) / dificultad_promedio_turno * 100.",
            "Suerte consolidacion % = (bultos_por_linea_operario - bultos_por_linea_promedio_turno) / bultos_por_linea_promedio_turno * 100.",
            "Suerte asignacion % = suerte dificultad % + suerte consolidacion %.",
        ],
    }

    payload = {
        "fecha": fecha,
        "turno": _turn_label(turno_key),
        "turno_key": turno_key,
        "fecha_desde": fecha_desde,
        "fecha_hasta": fecha_hasta,
        "rows": rows,
        "detail_rows": detail_normalized,
        "summary": {
            "operarios": len(rows),
            "movimientos": len(detail_normalized),
            "lineas_total": len(detail_normalized),
            "cantidad_total": round(total_cantidad, 2),
            "peso_total": round(total_peso, 2),
            "cambios_ubicacion_total": total_cambios_ubicacion,
            "saltos_recorrido_total": total_cambios_ubicacion,
            "saltos_teoricos_total": round(total_saltos, 2),
            "saltos_recorrido_fallback_total": round(total_saltos_fallback, 2),
            "saltos_hist_confiables": total_saltos_hist_conf,
            "saltos_hist_sin_mapa": total_saltos_hist_missing,
            "ubicaciones_hist_map_count": len(ubicaciones_hist_order),
            "distancia_estimada_total_m": total_cambios_ubicacion,
            "distancia_teorica_total": round(total_saltos, 2),
            "dificultad_promedio": round(avg_difficulty, 2),
            "cantidad_hora_promedio": round(avg_cantidad_hora, 2),
            "bultos_por_linea_promedio": round(avg_bultos_por_linea, 2),
            "almacenes": len(almacenes),
            "zonas": len(zonas),
            "source_name": source_name,
        },
        "insights": {
            "top_ajustado": rows[:5],
            "top_bruto": rows_bruto[:5],
            "inequidad_asignacion": inequidad,
            "comparaciones_similares": comparaciones[:6],
        },
        "filters": {
            "almacenes": sorted(almacenes),
            "operaciones": ["PICKING"],
            "estados": ["ALL"],
        },
        "explanation": explanation,
        "cache": {
            "source_name": source_name,
            "force_refresh": force_refresh,
            "turno_finalizado": turno_finalizado,
        },
    }
    resumen_hash = _hash_payload(payload)
    payload["cache"]["summary_hash"] = resumen_hash
    await _update_picking_cache_run_hash(
        fecha=fecha,
        turno_key=turno_key,
        resumen_hash=resumen_hash,
    )
    return payload


async def _load_picking_detail_for_turn(fecha: str, turno: str) -> tuple[str, str, str, bool, str, list[dict[str, Any]]]:
    turno_key, fecha_desde, fecha_hasta = _turn_range_for_date(fecha, turno)
    turno_finalizado = _turn_finished(fecha_hasta)
    cached_run = await _get_picking_cache_run_row(fecha, turno_key) if turno_finalizado else None
    if cached_run and not await _picking_cache_is_complete_for_closed_turn(cached_run, fecha_hasta):
        cached_run = None
    detail_rows = await _get_cached_picking_analysis_rows(fecha, turno_key) if cached_run else []
    source_name = "sqlite_cache" if cached_run else "oracle_productiva"
    if not cached_run:
        detail_rows = await asyncio.to_thread(
            query_productive_db_picking_analysis_detail,
            fecha_desde,
            fecha_hasta,
        )
        await _store_cached_picking_analysis_rows(
            fecha=fecha,
            turno_key=turno_key,
            turno_label=_turn_label(turno_key),
            fecha_desde=fecha_desde,
            fecha_hasta=fecha_hasta,
            rows=detail_rows,
            source_name="oracle_productiva",
        )
    return turno_key, fecha_desde, fecha_hasta, turno_finalizado, source_name, detail_rows


def _hour_slots(fecha_desde: str, fecha_hasta: str) -> list[dict[str, Any]]:
    start = _parse_dt(fecha_desde, "fecha_desde").replace(minute=0, second=0)
    end = _parse_dt(fecha_hasta, "fecha_hasta")
    slots = []
    cursor = start
    while cursor < end:
        next_hour = cursor + timedelta(hours=1)
        slots.append(
            {
                "key": cursor.strftime("%Y-%m-%d %H:00:00"),
                "label": cursor.strftime("%H"),
                "desde": cursor.strftime("%Y-%m-%d %H:%M:%S"),
                "hasta": min(next_hour, end).strftime("%Y-%m-%d %H:%M:%S"),
            }
        )
        cursor = next_hour
    return slots


def _hourly_confidence(movimientos: int, minutos_observados: float) -> str:
    if movimientos >= 8 and minutos_observados >= 30:
        return "alta"
    if movimientos >= 4 and minutos_observados >= 15:
        return "media"
    return "baja"


def _build_picking_hourly_productivity(
    *,
    fecha: str,
    turno_key: str,
    fecha_desde: str,
    fecha_hasta: str,
    turno_finalizado: bool,
    source_name: str,
    detail_rows: list[dict[str, Any]],
    almacen_filter: str = "ALL",
) -> dict[str, Any]:
    hours = _hour_slots(fecha_desde, fecha_hasta)
    hour_keys = {item["key"] for item in hours}
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    operarios: dict[str, dict[str, Any]] = {}
    almacenes = set()
    total_bultos = 0.0
    total_movimientos = 0

    selected_almacen = _safe_str(almacen_filter, "ALL").upper()
    for raw in detail_rows:
        fh_text = str(raw.get("FH_MOVIMIENTO") or "")
        if not fh_text:
            continue
        fh_dt = _parse_dt(fh_text.replace("T", " ")[:19], "fh_movimiento")
        hour_key = fh_dt.replace(minute=0, second=0).strftime("%Y-%m-%d %H:00:00")
        if hour_key not in hour_keys:
            continue

        legajo = _safe_str(raw.get("COPECREA"), "Sin legajo")
        nombre = _safe_str(raw.get("OPERARIO"), legajo)
        almacen = _safe_str(raw.get("ALMACEN"), "SIN MAPEAR")
        if selected_almacen != "ALL" and almacen.upper() != selected_almacen:
            continue
        cantidad = round(_safe_float(raw.get("CANTIDAD")), 2)
        almacenes.add(almacen)
        total_bultos += cantidad
        total_movimientos += 1

        op = operarios.setdefault(
            legajo,
            {
                "copecrea": legajo,
                "operario": nombre,
                "total_bultos": 0.0,
                "movimientos": 0,
                "horas_con_movimiento": 0,
                "almacenes": {},
            },
        )
        op["total_bultos"] += cantidad
        op["movimientos"] += 1
        op["almacenes"][almacen] = op["almacenes"].get(almacen, 0) + 1

        current = grouped.setdefault(
            (legajo, hour_key),
            {
                "hour_key": hour_key,
                "bultos": 0.0,
                "movimientos": 0,
                "primer_mov_dt": fh_dt,
                "ultimo_mov_dt": fh_dt,
            },
        )
        current["bultos"] += cantidad
        current["movimientos"] += 1
        if fh_dt < current["primer_mov_dt"]:
            current["primer_mov_dt"] = fh_dt
        if fh_dt > current["ultimo_mov_dt"]:
            current["ultimo_mov_dt"] = fh_dt

    rows = []
    observed_bultos = 0.0
    observed_minutes = 0.0
    active_cells = 0
    peak_hour = {"label": "", "bultos": 0.0}
    hour_totals = {item["key"]: 0.0 for item in hours}

    for (legajo, hour_key), cell in grouped.items():
        hour_totals[hour_key] += cell["bultos"]

    for hour in hours:
        if hour_totals[hour["key"]] > peak_hour["bultos"]:
            peak_hour = {"label": hour["label"], "bultos": round(hour_totals[hour["key"]], 2)}

    for legajo, op in operarios.items():
        cells = {}
        for hour in hours:
            raw_cell = grouped.get((legajo, hour["key"]))
            if not raw_cell:
                cells[hour["key"]] = {
                    "hour_key": hour["key"],
                    "bultos": 0.0,
                    "movimientos": 0,
                    "prod_calendario": 0.0,
                    "ritmo_observado": None,
                    "minutos_observados": 0.0,
                    "confianza": "baja",
                    "primer_mov": "",
                    "ultimo_mov": "",
                }
                continue

            minutos = round(max((raw_cell["ultimo_mov_dt"] - raw_cell["primer_mov_dt"]).total_seconds() / 60, 0.0), 1)
            ritmo = round(raw_cell["bultos"] / minutos * 60, 2) if minutos > 0 else None
            if raw_cell["movimientos"] > 0:
                active_cells += 1
                op["horas_con_movimiento"] += 1
            if ritmo is not None:
                observed_bultos += raw_cell["bultos"]
                observed_minutes += minutos
            cells[hour["key"]] = {
                "hour_key": hour["key"],
                "bultos": round(raw_cell["bultos"], 2),
                "movimientos": raw_cell["movimientos"],
                "prod_calendario": round(raw_cell["bultos"], 2),
                "ritmo_observado": ritmo,
                "minutos_observados": minutos,
                "confianza": _hourly_confidence(raw_cell["movimientos"], minutos),
                "primer_mov": raw_cell["primer_mov_dt"].strftime("%Y-%m-%d %H:%M:%S"),
                "ultimo_mov": raw_cell["ultimo_mov_dt"].strftime("%Y-%m-%d %H:%M:%S"),
            }
        rows.append(
            {
                "copecrea": op["copecrea"],
                "operario": op["operario"],
                "total_bultos": round(op["total_bultos"], 2),
                "movimientos": op["movimientos"],
                "horas_con_movimiento": op["horas_con_movimiento"],
                "promedio_calendario_hora_activa": round(op["total_bultos"] / max(op["horas_con_movimiento"], 1), 2),
                "almacen_principal": max(op.get("almacenes", {}), key=lambda k: op["almacenes"][k], default="SIN MAPEAR"),
                "cells": cells,
            }
        )

    rows.sort(key=lambda item: (-item["total_bultos"], item["operario"]))
    ritmo_promedio = round(observed_bultos / observed_minutes * 60, 2) if observed_minutes > 0 else 0.0
    return {
        "fecha": fecha,
        "turno": _turn_label(turno_key),
        "turno_key": turno_key,
        "fecha_desde": fecha_desde,
        "fecha_hasta": fecha_hasta,
        "hours": hours,
        "rows": rows,
        "summary": {
            "operarios": len(rows),
            "movimientos": total_movimientos,
            "bultos_total": round(total_bultos, 2),
            "horas": len(hours),
            "celdas_activas": active_cells,
            "promedio_bultos_hora_activa": round(total_bultos / max(active_cells, 1), 2),
            "ritmo_observado_promedio": ritmo_promedio,
            "hora_pico": peak_hour,
            "source_name": source_name,
            "turno_finalizado": turno_finalizado,
        },
        "filters": {
            "almacenes": sorted(almacenes),
            "operaciones": ["PICKING"],
            "almacen_actual": selected_almacen,
        },
        "cache": {
            "source_name": source_name,
            "hourly_cache_hit": source_name == "sqlite_cache",
            "turno_finalizado": turno_finalizado,
        },
        "notes": [
            "El ritmo observado es estimado: usa primer y ultimo movimiento registrado dentro de cada hora.",
            "La tabla de origen registra eventos con fecha/hora y bultos, no duracion real por traspaso.",
        ],
    }


def _date_range_days(fecha_desde: str, fecha_hasta: str) -> list[str]:
    start = datetime.strptime(fecha_desde, "%Y-%m-%d").date()
    end = datetime.strptime(fecha_hasta, "%Y-%m-%d").date()
    if end < start:
        raise HTTPException(status_code=400, detail="La fecha hasta no puede ser anterior a la fecha desde.")
    total_days = (end - start).days + 1
    if total_days > 45:
        raise HTTPException(status_code=400, detail="El rango historico no puede superar 45 dias.")
    return [(start + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(total_days)]


def _turn_hour_slots(turno_key: str) -> list[dict[str, Any]]:
    if turno_key == "manana":
        hours = list(range(6, 14))
    elif turno_key == "tarde":
        hours = list(range(14, 22))
    else:
        hours = [22, 23, 0, 1, 2, 3, 4, 5]
    return [
        {
            "key": f"{hour:02d}",
            "label": f"{hour:02d}",
            "desde": f"{hour:02d}:00",
            "hasta": f"{(hour + 1) % 24:02d}:00",
        }
        for hour in hours
    ]


def _build_picking_hourly_historical_productivity(
    *,
    fecha_desde_rango: str,
    fecha_hasta_rango: str,
    turno_key: str,
    source_name: str,
    detail_rows: list[dict[str, Any]],
    dias_consultados: int,
    almacen_filter: str = "ALL",
) -> dict[str, Any]:
    hours = _turn_hour_slots(turno_key)
    hour_keys = {item["key"] for item in hours}
    selected_almacen = _safe_str(almacen_filter, "ALL").upper()

    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    operarios: dict[str, dict[str, Any]] = {}
    almacenes = set()
    total_bultos = 0.0
    total_movimientos = 0

    for raw in detail_rows:
        fh_text = str(raw.get("FH_MOVIMIENTO") or "")
        if not fh_text:
            continue
        fh_dt = _parse_dt(fh_text.replace("T", " ")[:19], "fh_movimiento")
        day_key = fh_dt.strftime("%Y-%m-%d")
        hour_key = f"{fh_dt.hour:02d}"
        if hour_key not in hour_keys:
            continue

        legajo = _safe_str(raw.get("COPECREA"), "Sin legajo")
        nombre = _safe_str(raw.get("OPERARIO"), legajo)
        almacen = _safe_str(raw.get("ALMACEN"), "SIN MAPEAR")
        if selected_almacen != "ALL" and almacen.upper() != selected_almacen:
            continue

        cantidad = round(_safe_float(raw.get("CANTIDAD")), 2)
        almacenes.add(almacen)
        total_bultos += cantidad
        total_movimientos += 1

        op = operarios.setdefault(
            legajo,
            {
                "copecrea": legajo,
                "operario": nombre,
                "total_bultos": 0.0,
                "movimientos": 0,
                "dias_con_datos": set(),
            },
        )
        op["total_bultos"] += cantidad
        op["movimientos"] += 1
        op["dias_con_datos"].add(day_key)

        cell = grouped.setdefault(
            (legajo, hour_key, day_key),
            {
                "bultos": 0.0,
                "movimientos": 0,
                "primer_mov_dt": fh_dt,
                "ultimo_mov_dt": fh_dt,
            },
        )
        cell["bultos"] += cantidad
        cell["movimientos"] += 1
        if fh_dt < cell["primer_mov_dt"]:
            cell["primer_mov_dt"] = fh_dt
        if fh_dt > cell["ultimo_mov_dt"]:
            cell["ultimo_mov_dt"] = fh_dt

    rows = []
    active_cells = 0
    peak_hour = {"label": "", "bultos": 0.0}
    hour_totals = {item["key"]: 0.0 for item in hours}

    by_operator_hour: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for (legajo, hour_key, _day_key), cell in grouped.items():
        by_operator_hour[(legajo, hour_key)].append(cell)
        hour_totals[hour_key] += cell["bultos"]

    for hour in hours:
        if hour_totals[hour["key"]] > peak_hour["bultos"]:
            peak_hour = {"label": hour["label"], "bultos": round(hour_totals[hour["key"]], 2)}

    for legajo, op in operarios.items():
        cells = {}
        horas_con_movimiento = 0
        for hour in hours:
            day_cells = by_operator_hour.get((legajo, hour["key"]), [])
            if not day_cells:
                cells[hour["key"]] = {
                    "hour_key": hour["key"],
                    "bultos": 0.0,
                    "bultos_total": 0.0,
                    "movimientos": 0,
                    "prod_calendario": 0.0,
                    "ritmo_observado": None,
                    "minutos_observados": 0.0,
                    "dias_con_datos": 0,
                    "confianza": "baja",
                    "primer_mov": "",
                    "ultimo_mov": "",
                }
                continue

            dias_con_datos = len(day_cells)
            bultos_total = round(sum(item["bultos"] for item in day_cells), 2)
            movimientos = sum(item["movimientos"] for item in day_cells)
            minutos_observados = round(
                sum(max((item["ultimo_mov_dt"] - item["primer_mov_dt"]).total_seconds() / 60, 0.0) for item in day_cells),
                1,
            )
            promedio_hora = round(bultos_total / max(dias_con_datos, 1), 2)
            ritmo = round(bultos_total / minutos_observados * 60, 2) if minutos_observados > 0 else None
            active_cells += 1
            horas_con_movimiento += 1
            cells[hour["key"]] = {
                "hour_key": hour["key"],
                "bultos": promedio_hora,
                "bultos_total": bultos_total,
                "movimientos": movimientos,
                "prod_calendario": promedio_hora,
                "ritmo_observado": ritmo,
                "minutos_observados": minutos_observados,
                "dias_con_datos": dias_con_datos,
                "confianza": _hourly_confidence(movimientos, minutos_observados),
                "primer_mov": min(item["primer_mov_dt"] for item in day_cells).strftime("%Y-%m-%d %H:%M:%S"),
                "ultimo_mov": max(item["ultimo_mov_dt"] for item in day_cells).strftime("%Y-%m-%d %H:%M:%S"),
            }
        rows.append(
            {
                "copecrea": op["copecrea"],
                "operario": op["operario"],
                "total_bultos": round(op["total_bultos"], 2),
                "movimientos": op["movimientos"],
                "horas_con_movimiento": horas_con_movimiento,
                "dias_con_datos": len(op["dias_con_datos"]),
                "promedio_calendario_hora_activa": round(op["total_bultos"] / max(horas_con_movimiento, 1), 2),
                "cells": cells,
            }
        )

    rows.sort(key=lambda item: (-item["total_bultos"], item["operario"]))
    return {
        "modo": "historico",
        "fecha_desde_rango": fecha_desde_rango,
        "fecha_hasta_rango": fecha_hasta_rango,
        "fecha_desde": fecha_desde_rango,
        "fecha_hasta": fecha_hasta_rango,
        "turno": _turn_label(turno_key),
        "turno_key": turno_key,
        "hours": hours,
        "rows": rows,
        "summary": {
            "operarios": len(rows),
            "movimientos": total_movimientos,
            "bultos_total": round(total_bultos, 2),
            "dias_consultados": dias_consultados,
            "horas": len(hours),
            "celdas_activas": active_cells,
            "promedio_bultos_hora_activa": round(total_bultos / max(active_cells, 1), 2),
            "hora_pico": peak_hour,
            "source_name": source_name,
            "turno_finalizado": True,
        },
        "filters": {
            "almacenes": sorted(almacenes),
            "operaciones": ["PICKING"],
            "almacen_actual": selected_almacen,
        },
        "cache": {
            "source_name": source_name,
            "hourly_cache_hit": "sqlite_cache" in source_name and "oracle_productiva" not in source_name,
            "turno_finalizado": True,
        },
        "notes": [
            "Modo historico: cada celda muestra el promedio de bultos de esa hora en los dias con datos.",
            "El tooltip conserva bultos totales, movimientos y dias con datos para dar contexto.",
        ],
    }


def _build_picking_ia_context(analisis_base: dict[str, Any]) -> str:
    summary = analisis_base.get("summary", {})
    rows = analisis_base.get("rows", [])[:8]
    insights = analisis_base.get("insights", {})
    inequidad = insights.get("inequidad_asignacion", [])[:5]
    comparaciones = insights.get("comparaciones_similares", [])[:5]

    lines = [
        "ANALISIS BASE DE PICKING",
        f"Fecha: {analisis_base.get('fecha')}",
        f"Turno: {analisis_base.get('turno')}",
        "",
        "RESUMEN",
        f"- Operarios: {summary.get('operarios', 0)}",
        f"- Movimientos: {summary.get('movimientos', 0)}",
        f"- Cantidad total: {summary.get('cantidad_total', 0)}",
        f"- Peso total: {summary.get('peso_total', 0)}",
        f"- Cantidad/hora promedio: {summary.get('cantidad_hora_promedio', 0)}",
        f"- Dificultad promedio: {summary.get('dificultad_promedio', 0)}",
        "",
        "OPERARIOS DESTACADOS",
    ]
    lines.extend(
        [
            f"- {row['operario']}: bruto {row['cantidad_hora']} /h, ajustado {row['productividad_ajustada']} /h, dificultad {row['indice_dificultad']}, suerte {row['suerte_asignacion_pct']}%"
            for row in rows
        ]
        or ["- Sin operarios con datos."]
    )
    lines.append("")
    lines.append("POSIBLES INEQUIDADES")
    lines.extend(
        [
            f"- {item['operario']}: {item['tipo']}, dificultad {item['indice_dificultad']}, suerte {item['suerte_asignacion_pct']}%"
            for item in inequidad
        ]
        or ["- Sin casos marcados."]
    )
    lines.append("")
    lines.append("COMPARACIONES BAJO CONDICIONES SIMILARES")
    lines.extend(
        [
            f"- Zona {item['zona_principal']}: {item['operario_a']} {item['cantidad_hora_a']}/h vs {item['operario_b']} {item['cantidad_hora_b']}/h con dificultad {item['indice_dificultad_a']} vs {item['indice_dificultad_b']}."
            for item in comparaciones
        ]
        or ["- Sin comparaciones fuertes."]
    )
    return "\n".join(lines)


@router.get("/picking/base")
async def get_picking_base_analysis(
    fecha: str = Query(..., description="YYYY-MM-DD"),
    turno: str = Query(..., description="Mañana, Tarde o Noche"),
    force_refresh: bool = Query(False, description="Si true, rehace la consulta a Oracle y refresca cache local"),
):
    try:
        return await build_picking_base_analysis(fecha, turno, force_refresh=force_refresh)
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    except Exception as exc:
        logger.exception("Error generando analisis base de picking")
        raise HTTPException(status_code=500, detail=f"No se pudo generar el analisis base de picking: {exc}")


@router.get("/picking/por-hora")
async def get_picking_hourly_productivity(
    fecha: str = Query(..., description="YYYY-MM-DD"),
    turno: str = Query(..., description="MaÃ±ana, Tarde o Noche"),
    almacen: str = Query("ALL", description="Almacen a filtrar o ALL"),
):
    try:
        turno_key, fecha_desde, fecha_hasta, turno_finalizado, source_name, detail_rows = await _load_picking_detail_for_turn(
            fecha,
            turno,
        )
        return _build_picking_hourly_productivity(
            fecha=fecha,
            turno_key=turno_key,
            fecha_desde=fecha_desde,
            fecha_hasta=fecha_hasta,
            turno_finalizado=turno_finalizado,
            source_name=source_name,
            detail_rows=detail_rows,
            almacen_filter=almacen,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    except Exception as exc:
        logger.exception("Error generando productividad por hora de picking")
        raise HTTPException(status_code=500, detail=f"No se pudo generar productividad por hora: {exc}")


@router.get("/picking/por-hora/historico")
async def get_picking_hourly_historical_productivity(
    fecha_desde: str = Query(..., description="YYYY-MM-DD"),
    fecha_hasta: str = Query(..., description="YYYY-MM-DD"),
    turno: str = Query(..., description="Mañana, Tarde o Noche"),
    almacen: str = Query("ALL", description="Almacen a filtrar o ALL"),
):
    try:
        turno_key = _normalize_turno(turno)
        dias = _date_range_days(fecha_desde, fecha_hasta)
        all_rows: list[dict[str, Any]] = []
        sources = set()
        for fecha in dias:
            _turno_key, _desde, _hasta, _finalizado, source_name, detail_rows = await _load_picking_detail_for_turn(
                fecha,
                turno_key,
            )
            all_rows.extend(detail_rows)
            sources.add(source_name)

        if not sources:
            source_name = "sin_datos"
        elif len(sources) == 1:
            source_name = next(iter(sources))
        else:
            source_name = "+".join(sorted(sources))

        return _build_picking_hourly_historical_productivity(
            fecha_desde_rango=fecha_desde,
            fecha_hasta_rango=fecha_hasta,
            turno_key=turno_key,
            source_name=source_name,
            detail_rows=all_rows,
            dias_consultados=len(dias),
            almacen_filter=almacen,
        )
    except HTTPException:
        raise
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    except Exception as exc:
        logger.exception("Error generando productividad por hora historica de picking")
        raise HTTPException(status_code=500, detail=f"No se pudo generar productividad por hora historica: {exc}")


@router.post("/picking/ia")
async def post_picking_analysis_ia(req: PickingAnalisisIARequest):
    provider = (req.provider or os.getenv("AI_PROVIDER", "claude")).lower()
    try:
        summary = req.analisis_base.get("summary", {}) if isinstance(req.analisis_base, dict) else {}
        fecha = _safe_str(req.analisis_base.get("fecha"), "")
        turno_key = _safe_str(req.analisis_base.get("turno_key"), "")
        fecha_hasta = _safe_str(req.analisis_base.get("fecha_hasta"), "")
        turno_finalizado = _turn_finished(fecha_hasta) if fecha_hasta else False
        summary_hash = _safe_str(req.analisis_base.get("cache", {}).get("summary_hash"), "") or _hash_payload(req.analisis_base)
        if fecha and turno_key:
            cached_row = await _get_picking_cache_run_row(fecha, turno_key)
            if (
                turno_finalizado
                and cached_row
                and cached_row["ia_json"]
                and cached_row["ia_prompt_version"] == PICKING_ANALISIS_IA_PROMPT_VERSION
            ):
                cached_payload = json.loads(cached_row["ia_json"])
                cached_payload["cache"] = {
                    "ia_cache_hit": True,
                    "ia_generated_at": cached_row["ia_generated_at"],
                    "turno_finalizado": True,
                }
                logger.info(
                    "[picking-ia] Cache finalizado fecha=%s turno=%s provider_original=%s",
                    fecha,
                    turno_key,
                    cached_row["ia_provider"],
                )
                return cached_payload
            if (
                cached_row
                and cached_row["ia_json"]
                and cached_row["ia_provider"] == provider
                and cached_row["ia_prompt_version"] == PICKING_ANALISIS_IA_PROMPT_VERSION
                and cached_row["ia_summary_hash"] == summary_hash
            ):
                cached_payload = json.loads(cached_row["ia_json"])
                cached_payload["cache"] = {
                    "ia_cache_hit": True,
                    "ia_generated_at": cached_row["ia_generated_at"],
                    "turno_finalizado": turno_finalizado,
                }
                logger.info(
                    "[picking-ia] Cache hit fecha=%s turno=%s provider=%s",
                    fecha,
                    turno_key,
                    provider,
                )
                return cached_payload

        logger.info(
            "[picking-ia] Ejecutar IA solicitado fecha=%s turno=%s provider=%s source=%s operarios=%s movimientos=%s",
            fecha,
            req.analisis_base.get("turno"),
            provider,
            req.analisis_base.get("cache", {}).get("source_name") or summary.get("source_name"),
            summary.get("operarios"),
            summary.get("movimientos"),
        )
        context = _build_picking_ia_context(req.analisis_base)
        raw_text, model_used = await _call_ai(
            provider,
            SYSTEM_PICKING_ANALISIS_IA,
            [{"role": "user", "content": context}],
        )
        parsed = _normalize_operational_ai_payload(json.loads(_extract_json(raw_text)))
        payload = {
            "provider": provider,
            "model_used": model_used,
            "analisis": parsed,
            "cache": {
                "ia_cache_hit": False,
                "turno_finalizado": turno_finalizado,
            },
        }
        if fecha and turno_key:
            await _update_picking_cache_run_ia(
                fecha=fecha,
                turno_key=turno_key,
                provider=provider,
                model_used=model_used,
                summary_hash=summary_hash,
                ia_payload={
                    "provider": provider,
                    "model_used": model_used,
                    "analisis": parsed,
                },
            )
        return payload
    except Exception as exc:
        logger.exception("Error generando lectura IA de picking")
        raise HTTPException(status_code=500, detail=f"No se pudo generar la lectura IA de picking: {exc}")


@router.post("/picking/por-hora/tendencia-ia")
async def post_picking_hourly_trend_ia(req: HourlyTrendIARequest):
    provider = (req.provider or os.getenv("AI_PROVIDER", "claude")).lower()
    try:
        if not isinstance(req.resumen, dict) or not req.resumen:
            raise HTTPException(status_code=400, detail="resumen es requerido.")
        summary_hash = _hash_payload(req.resumen)
        cache_key = hashlib.sha256(
            f"{provider}|{HOURLY_TREND_IA_PROMPT_VERSION}|{summary_hash}".encode("utf-8")
        ).hexdigest()
        cached_row = await _get_hourly_trend_ia_cache(cache_key)
        if cached_row and not req.force_refresh:
            cached_payload = json.loads(cached_row["ia_json"])
            cached_payload["cache"] = {
                "ia_cache_hit": True,
                "ia_generated_at": cached_row["updated_at"],
            }
            return cached_payload

        context = _build_hourly_trend_ia_context(req.resumen)
        raw_text, model_used = await _call_ai(
            provider,
            SYSTEM_HOURLY_TREND_IA,
            [{"role": "user", "content": context}],
        )
        parsed = _normalize_operational_ai_payload(json.loads(_extract_json(raw_text)))
        payload = {
            "provider": provider,
            "model_used": model_used,
            "analisis": parsed,
            "cache": {
                "ia_cache_hit": False,
            },
        }
        await _store_hourly_trend_ia_cache(
            cache_key=cache_key,
            provider=provider,
            model_used=model_used,
            summary_hash=summary_hash,
            request_payload=req.resumen,
            ia_payload={
                "provider": provider,
                "model_used": model_used,
                "analisis": parsed,
            },
        )
        return payload
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Error generando tendencia IA por hora")
        raise HTTPException(status_code=500, detail=f"No se pudo generar la tendencia IA por hora: {exc}")


@router.post("/online/acciones-ia")
async def post_productividad_online_acciones_ia(req: OnlineOperativoIARequest):
    provider = (req.provider or os.getenv("AI_PROVIDER", "claude")).lower()
    try:
        if not isinstance(req.resumen, dict) or not req.resumen:
            raise HTTPException(status_code=400, detail="resumen es requerido.")
        context = _build_online_operativo_ia_context(req.resumen)
        raw_text, model_used = await _call_ai(
            provider,
            SYSTEM_PRODUCTIVIDAD_ONLINE_IA,
            [{"role": "user", "content": context}],
        )
        parsed = _normalize_operational_ai_payload(json.loads(_extract_json(raw_text)))
        return {
            "provider": provider,
            "model_used": model_used,
            "analisis": parsed,
            "cache": {
                "ia_cache_hit": False,
                "prompt_version": ONLINE_OPERATIVO_IA_PROMPT_VERSION,
            },
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Error generando acciones IA online")
        raise HTTPException(status_code=500, detail=f"No se pudieron generar acciones IA online: {exc}")


@router.get("/turno/evaluacion")
async def get_turno_evaluacion(
    fecha: str = Query(..., description="YYYY-MM-DD"),
    turno: str = Query(..., description="Mañana, Tarde o Noche"),
):
    turno_key, fecha_desde, fecha_hasta = _turn_range_for_date(fecha, turno)
    if not _turn_finished(fecha_hasta):
        raise HTTPException(
            status_code=409,
            detail="La evaluacion historica se habilita cuando el turno finaliza. Para seguimiento en vivo usa Por hora o Dificultad.",
        )
    online_payload = await get_productividad_online(fecha=fecha, turno=turno)
    allowed_operations = _allowed_online_operations()
    current = _summarize_online_detail_rows(
        online_payload.get("detail_rows", []),
        allowed_operations=allowed_operations,
        fecha=fecha,
        turno_key=turno_key,
        turno_label=_turn_label(turno_key),
        fecha_desde=fecha_desde,
        fecha_hasta=fecha_hasta,
    )
    historical_metrics = await _get_online_historical_metrics(fecha, turno_key, allowed_operations, limit=12)
    baseline = _historical_baseline(historical_metrics)
    evaluation = _build_turno_evaluation_payload(current, baseline)
    evaluation["historical_turns"] = historical_metrics
    evaluation["cache"] = {
        "source_name": online_payload.get("cache", {}).get("source_name"),
        "turno_finalizado": True,
        "historical_turns": baseline.get("turnos", 0),
    }
    await _update_online_cache_evaluation(fecha, turno_key, evaluation)
    return evaluation


@router.post("/turno/evaluacion-ia")
async def post_turno_evaluacion_ia(req: TurnoEvaluacionIARequest):
    provider = (req.provider or os.getenv("AI_PROVIDER", "claude")).lower()
    try:
        if not isinstance(req.evaluacion, dict) or not req.evaluacion:
            raise HTTPException(status_code=400, detail="evaluacion es requerida.")
        fecha = _safe_str(req.evaluacion.get("fecha"), "")
        turno_key = _safe_str(req.evaluacion.get("turno_key"), "")
        summary_hash = _hash_payload(req.evaluacion)
        if fecha and turno_key:
            cached_row = await _get_productividad_online_cache_run(fecha, turno_key)
            if (
                cached_row
                and not req.force_refresh
                and cached_row["ia_json"]
                and cached_row["ia_provider"] == provider
                and cached_row["ia_prompt_version"] == TURNO_EVALUACION_IA_PROMPT_VERSION
                and cached_row["ia_summary_hash"] == summary_hash
            ):
                cached_payload = json.loads(cached_row["ia_json"])
                cached_payload["cache"] = {
                    "ia_cache_hit": True,
                    "ia_generated_at": cached_row["ia_generated_at"],
                    "prompt_version": TURNO_EVALUACION_IA_PROMPT_VERSION,
                }
                return cached_payload
        context = _build_turno_evaluacion_ia_context(req.evaluacion)
        raw_text, model_used = await _call_ai(
            provider,
            SYSTEM_TURNO_EVALUACION_IA,
            [{"role": "user", "content": context}],
        )
        parsed = json.loads(_extract_json(raw_text))
        payload = {
            "provider": provider,
            "model_used": model_used,
            "analisis": parsed,
            "cache": {
                "ia_cache_hit": False,
                "prompt_version": TURNO_EVALUACION_IA_PROMPT_VERSION,
            },
        }
        if fecha and turno_key:
            await _update_online_cache_ia(
                fecha=fecha,
                turno_key=turno_key,
                provider=provider,
                model_used=model_used,
                summary_hash=summary_hash,
                ia_payload=payload,
            )
        return payload
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Error generando evaluacion IA de turno")
        raise HTTPException(status_code=500, detail=f"No se pudo generar evaluacion IA de turno: {exc}")


@router.get("/picking/tiempos-muertos")
async def get_picking_tiempos_muertos(
    fecha: str = Query(..., description="YYYY-MM-DD"),
    turno: str = Query(..., description="MaÃ±ana, Tarde o Noche"),
    umbral_pedido: int = Query(10, ge=1, le=240, description="Minutos para cambio de pedido"),
    umbral_pallet: int = Query(15, ge=1, le=240, description="Minutos para cambio de pallet"),
    umbral_almacen: int = Query(25, ge=1, le=240, description="Minutos para cambio de almacen"),
    extra_transporte: int = Query(10, ge=0, le=240, description="Minutos extra si hay transporte de pallets"),
):
    turno_key, fecha_desde, fecha_hasta = _turn_range_for_date(fecha, turno)
    logger.info(
        "[picking-tiempos-muertos] Consultando Oracle turno=%s rango=%s..%s",
        _turn_label(turno_key),
        fecha_desde,
        fecha_hasta,
    )
    try:
        detail_rows = await asyncio.to_thread(
            query_productive_db_picking_tiempos_muertos,
            fecha_desde,
            fecha_hasta,
        )
        tnc_rows = await asyncio.to_thread(
            query_productive_db_picking_tnc,
            fecha_desde,
            fecha_hasta,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    except Exception as exc:
        logger.exception("Error consultando tiempos muertos de picking")
        raise HTTPException(status_code=500, detail=f"No se pudo consultar Oracle: {exc}")

    payload = _build_picking_idle_analysis(
        detail_rows,
        tnc_rows,
        fecha,
        turno_key,
        fecha_desde,
        fecha_hasta,
        pedido_threshold=umbral_pedido,
        pallet_threshold=umbral_pallet,
        almacen_threshold=umbral_almacen,
        transporte_extra=extra_transporte,
    )
    logger.info(
        "[picking-tiempos-muertos] Listo: %s movimientos, %s casos",
        payload["summary"]["movimientos_total"],
        payload["summary"]["casos_total"],
    )
    return payload


@router.get("/tnc")
async def get_tnc_monitor(
    fecha: str = Query(..., description="YYYY-MM-DD"),
    turno: str = Query(..., description="MaÃ±ana, Tarde o Noche"),
):
    turno_key, fecha_desde, fecha_hasta = _turn_range_for_date(fecha, turno)
    logger.info(
        "[tnc-monitor] Consultando Oracle turno=%s rango=%s..%s",
        _turn_label(turno_key),
        fecha_desde,
        fecha_hasta,
    )
    try:
        raw_rows = await asyncio.to_thread(query_productive_db_tnc_monitor, fecha_desde, fecha_hasta)
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    except Exception as exc:
        logger.exception("Error consultando TNC")
        raise HTTPException(status_code=500, detail=f"No se pudo consultar Oracle: {exc}")

    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    estados = set()
    for row in raw_rows:
        estado = _safe_str(row.get("ESTADO"), "")
        estado_tiempo = _safe_str(row.get("ESTADO_TIEMPO"), "")
        estados.add(estado)
        legajo = _safe_str(row.get("LEGAJO"), "")
        tnc = _safe_str(row.get("TNC"), "")
        codigo = _safe_str(row.get("CODIGO_TNC"), "")
        dia_tnc = _safe_str(row.get("DIA_TNC"), "") or fecha
        minutos = int(_safe_float(row.get("MINUTOS")))
        tope = int(_safe_float(row.get("TOPE")))
        key = (legajo, codigo or tnc, dia_tnc)
        group = grouped.setdefault(
            key,
            {
                "legajo": legajo,
                "operario": _safe_str(row.get("OPERARIO"), ""),
                "area": _safe_str(row.get("AREA"), ""),
                "puesto": _safe_str(row.get("PUESTO"), ""),
                "foto": _safe_str(row.get("FOTO"), ""),
                "fecha": dia_tnc,
                "codigo_tnc": codigo,
                "tnc": tnc,
                "estado": "Finalizado",
                "inicio": _safe_str(row.get("INICIO"), ""),
                "fin": _safe_str(row.get("FIN"), ""),
                "minutos": 0,
                "tope": tope,
                "cantidad": 0,
                "detalle": [],
            },
        )
        group["cantidad"] += 1
        group["minutos"] += minutos
        group["tope"] = max(int(group.get("tope") or 0), tope)
        if estado == "Activo":
            group["estado"] = "Activo"
        inicio = _safe_str(row.get("INICIO"), "")
        fin = _safe_str(row.get("FIN"), "")
        if inicio and (not group["inicio"] or inicio < group["inicio"]):
            group["inicio"] = inicio
        if fin and (not group["fin"] or fin > group["fin"]):
            group["fin"] = fin
        group["detalle"].append(
            {
                "inicio": inicio,
                "fin": fin,
                "estado": estado,
                "minutos": minutos,
                "tope": tope,
                "diferencia": int(_safe_float(row.get("DIFERENCIA"))),
                "estado_tiempo_original": estado_tiempo,
            }
        )

    rows = []
    for group in grouped.values():
        tope = int(group["tope"] or 0)
        minutos = int(group["minutos"] or 0)
        diferencia = minutos - tope if tope > 0 else 0
        excedido = bool(tope > 0 and minutos > tope)
        group["diferencia"] = diferencia
        group["estado_tiempo"] = "Excedido" if excedido else "Dentro de tope"
        group["excedido"] = excedido
        rows.append(group)
    rows.sort(key=lambda item: (item["fecha"], item["inicio"], item["legajo"], item["tnc"]), reverse=True)

    return {
        "fecha": fecha,
        "turno": _turn_label(turno_key),
        "turno_key": turno_key,
        "fecha_desde": fecha_desde,
        "fecha_hasta": fecha_hasta,
        "rows": rows,
        "summary": {
            "total": sum(int(item.get("cantidad") or 0) for item in rows),
            "grupos": len(rows),
            "activos": sum(1 for item in rows if item["estado"] == "Activo"),
            "finalizados": sum(1 for item in rows if item["estado"] == "Finalizado"),
            "excedidos": sum(1 for item in rows if item["excedido"]),
            "source_name": "oracle_productiva",
        },
        "filters": {
            "estados": ["Todos", *sorted(estados)],
        },
    }


@router.get("/tnc/maestro")
async def get_tnc_master():
    try:
        raw_rows = await asyncio.to_thread(query_productive_db_tnc_master)
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    except Exception as exc:
        logger.exception("Error consultando maestro TNC")
        raise HTTPException(status_code=500, detail=f"No se pudo consultar maestro TNC: {exc}")

    rows = []
    seen = set()
    for row in raw_rows:
        key = (
            _safe_str(row.get("ALMACEN"), ""),
            _safe_str(row.get("CODIGO_TNC"), ""),
        )
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "empresa": _safe_str(row.get("EMPRESA"), ""),
                "almacen": _safe_str(row.get("ALMACEN"), ""),
                "codigo_tnc": _safe_str(row.get("CODIGO_TNC"), ""),
                "codigo_productividad": _safe_str(row.get("CODIGO_PRODUCTIVIDAD"), ""),
                "descripcion_tnc": _safe_str(row.get("DESCRIPCION_TNC"), ""),
                "requiere_autorizacion": _safe_str(row.get("REQUIEREAUTORIZACION"), ""),
                "duracion_minutos": int(_safe_float(row.get("DURACION_MINUTOS_WF"))),
                "duracion_minutos_wf": int(_safe_float(row.get("DURACION_MINUTOS_WF"))),
                "duracion_minutos_productividad": int(_safe_float(row.get("DURACION_MINUTOS_PRODUCTIVIDAD"))),
                "tiene_tiempo_maximo": _safe_str(row.get("TIENE_TIEMPO_MAXIMO"), ""),
                "tiene_tolerancia_x_exceso": _safe_str(row.get("TIENE_TOLERANCIA_X_EXCESO"), ""),
                "tolerancia_x_exceso": int(_safe_float(row.get("TOLERANCIA_X_EXCESO"))),
                "cantidad_de_ocurrencias": int(_safe_float(row.get("CANTIDAD_DE_OCURRENCIAS"))),
                "tipo_tnc": _safe_str(row.get("TIPOTNC"), ""),
            }
        )
    rows.sort(key=lambda item: (int(item["codigo_tnc"] or 0) if str(item["codigo_tnc"]).isdigit() else 0, item["descripcion_tnc"]))
    return {
        "rows": rows,
        "summary": {
            "total": len(rows),
            "con_tope": sum(1 for item in rows if item["duracion_minutos"] > 0),
            "sin_tope": sum(1 for item in rows if item["duracion_minutos"] <= 0),
            "source_name": "oracle_productiva",
        },
    }


@router.get("/tnc/indicadores")
async def get_tnc_indicators(
    fecha_desde: str = Query(..., description="YYYY-MM-DD"),
    fecha_hasta: str = Query(..., description="YYYY-MM-DD"),
    force_refresh: bool = Query(False, description="Fuerza refresco desde Oracle para el rango"),
):
    try:
        desde_dt = datetime.strptime(fecha_desde, "%Y-%m-%d")
        hasta_dt = datetime.strptime(fecha_hasta, "%Y-%m-%d")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Las fechas deben tener formato YYYY-MM-DD.") from exc
    if hasta_dt < desde_dt:
        raise HTTPException(status_code=400, detail="La fecha hasta no puede ser menor que la fecha desde.")
    if (hasta_dt - desde_dt).days > 366:
        raise HTTPException(status_code=400, detail="El rango maximo permitido es de 366 dias.")

    logger.info("[tnc-indicadores] Asegurando cache rango=%s..%s", fecha_desde, fecha_hasta)
    try:
        cache_status = await ensure_tnc_cache_range(
            fecha_desde,
            fecha_hasta,
            force_refresh=force_refresh,
            stop_on_error=True,
            max_refresh_days=31,
        )
        raw_rows = await _load_tnc_cache_rows(fecha_desde, fecha_hasta)
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))
    except Exception as exc:
        logger.exception("Error consultando indicadores TNC")
        raise HTTPException(status_code=500, detail=f"No se pudo consultar indicadores TNC: {exc}")

    payload = _build_tnc_indicators(
        raw_rows,
        desde_dt.strftime("%Y-%m-%d 00:00:00"),
        (hasta_dt + timedelta(days=1)).strftime("%Y-%m-%d 00:00:00"),
    )
    payload["cache"] = cache_status
    payload["summary"]["source_name"] = "sqlite_tnc_cache"
    return payload


@router.post("/tnc/cache/backfill")
async def backfill_tnc_cache(
    dias: int = Query(30, ge=1, le=90, description="Cantidad de dias hacia atras a sincronizar"),
    force_refresh: bool = Query(False, description="Reconsulta Oracle aunque el dia ya este cacheado"),
):
    hasta_dt = datetime.now().date()
    desde_dt = hasta_dt - timedelta(days=dias - 1)
    logger.info(
        "[tnc-cache-backfill] Sincronizando ultimos %s dias (%s..%s), force=%s",
        dias,
        desde_dt.isoformat(),
        hasta_dt.isoformat(),
        force_refresh,
    )
    cache_status = await ensure_tnc_cache_range(
        desde_dt.isoformat(),
        hasta_dt.isoformat(),
        force_refresh=force_refresh,
        stop_on_error=False,
        max_refresh_days=90,
    )
    return {
        "fecha_desde": desde_dt.isoformat(),
        "fecha_hasta": hasta_dt.isoformat(),
        "dias": dias,
        "force_refresh": force_refresh,
        "cache": cache_status,
    }


@router.post("/export/xlsx")
async def export_xlsx(req: XlsxExportRequest):
    try:
        import xlsxwriter
    except ImportError as exc:
        raise HTTPException(status_code=500, detail="Falta instalar xlsxwriter para exportar XLSX.") from exc

    columns = req.columns[:80]
    rows = req.rows[:20000]
    if not columns:
        raise HTTPException(status_code=400, detail="No hay columnas para exportar.")

    output = io.BytesIO()
    workbook = xlsxwriter.Workbook(output, {"in_memory": True})
    safe_sheet = "".join(ch for ch in (req.sheet_name or "Datos") if ch not in r"[]:*?/\\")[:31] or "Datos"
    worksheet = workbook.add_worksheet(safe_sheet)
    header_fmt = workbook.add_format({"bold": True, "bg_color": "#343A40", "font_color": "#FFFFFF", "border": 1})
    text_fmt = workbook.add_format({"border": 1})
    number_fmt = workbook.add_format({"border": 1, "num_format": "#,##0.00"})

    for col_idx, col in enumerate(columns):
        worksheet.write(0, col_idx, col.label, header_fmt)

    for row_idx, row in enumerate(rows, start=1):
        for col_idx, col in enumerate(columns):
            value = row.get(col.key, "")
            if isinstance(value, bool):
                worksheet.write(row_idx, col_idx, "Si" if value else "No", text_fmt)
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                worksheet.write_number(row_idx, col_idx, float(value), number_fmt)
            elif value is None:
                worksheet.write(row_idx, col_idx, "", text_fmt)
            else:
                worksheet.write(row_idx, col_idx, str(value), text_fmt)

    for col_idx, col in enumerate(columns):
        max_len = len(col.label)
        for row in rows[:500]:
            max_len = max(max_len, len(str(row.get(col.key, "") or "")))
        worksheet.set_column(col_idx, col_idx, min(max(max_len + 2, 10), 48))
    worksheet.freeze_panes(1, 0)
    worksheet.autofilter(0, 0, max(len(rows), 1), len(columns) - 1)
    workbook.close()
    output.seek(0)

    filename = (req.filename or "vigia_export.xlsx").replace("\\", "_").replace("/", "_")
    if not filename.lower().endswith(".xlsx"):
        filename += ".xlsx"
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/online")
async def get_productividad_online(
    fecha: str = Query(..., description="YYYY-MM-DD"),
    turno: str = Query(..., description="Mañana, Tarde o Noche"),
):
    turno_key, fecha_desde, fecha_hasta = _turn_range_for_date(fecha, turno)
    allowed_operations = _allowed_online_operations()
    turno_finalizado = _turn_finished(fecha_hasta)
    cached_run = await _get_productividad_online_cache_run(fecha, turno_key) if turno_finalizado else None
    detail_rows = await _get_cached_productividad_online_rows(fecha, turno_key) if cached_run else []
    source_name = "sqlite_cache" if cached_run else "oracle_productiva"

    if cached_run:
        logger.info(
            "[productividad-online] Cache hit turno finalizado=%s rango=%s..%s rows=%s",
            _turn_label(turno_key),
            fecha_desde,
            fecha_hasta,
            len(detail_rows),
        )
    else:
        logger.info(
            "[productividad-online] Consultando Oracle turno=%s rango=%s..%s finalizado=%s",
            _turn_label(turno_key),
            fecha_desde,
            fecha_hasta,
            turno_finalizado,
        )
        try:
            detail_rows = await asyncio.to_thread(query_productive_db_online, fecha_desde, fecha_hasta)
            await _store_cached_productividad_online_rows(
                fecha=fecha,
                turno_key=turno_key,
                turno_label=_turn_label(turno_key),
                fecha_desde=fecha_desde,
                fecha_hasta=fecha_hasta,
                rows=detail_rows,
            )
            logger.info("[productividad-online] Oracle OK: %s movimientos guardados en cache", len(detail_rows))
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc))
        except Exception as exc:
            logger.exception("Error consultando productividad online")
            raise HTTPException(status_code=500, detail=f"No se pudo consultar Oracle: {exc}")

    normalized_rows = []
    normalized_detail_rows = []
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    almacenes = set()
    operaciones = set()
    operarios_unicos = set()
    operarios_online = set()
    now_dt = datetime.now()

    for row in detail_rows:
        operacion = _normalize_operacion_name(_safe_str(row.get("OPERACION")))
        if allowed_operations and operacion not in allowed_operations:
            continue
        almacen = _safe_str(row.get("ALMACEN"), "SIN MAPEAR")
        legajo = _safe_str(row.get("COPECREA"))
        operario = _safe_str(row.get("OPERARIO"))
        fh_text = str(row.get("FH_MOVIMIENTO") or "")
        fh_dt = _parse_dt(fh_text.replace("T", " ")[:19], "fh_movimiento") if fh_text else None
        cantidad = round(_safe_float(row.get("CANTIDAD")), 2)
        peso = round(_safe_float(row.get("PESO")), 2)
        pallet = _safe_str(row.get("NRO_PALLET"))
        zona_origen = _safe_str(row.get("ZONA_ORIGEN"), "")
        ubic_origen = _safe_str(row.get("UBIC_ORIGEN"), "")

        normalized_detail_rows.append(
            {
                "almacen": almacen,
                "copecrea": legajo,
                "operario": operario,
                "operacion": operacion,
                "fh_movimiento": fh_text,
                "zona_origen": zona_origen,
                "ubic_origen": ubic_origen,
                "nro_pallet": pallet,
                "cantidad": cantidad,
                "peso": peso,
            }
        )

        almacenes.add(almacen)
        operaciones.add(operacion)
        if legajo:
            operarios_unicos.add(legajo)

        key = (almacen, legajo, operacion)
        current = grouped.get(key)
        if not current:
            current = {
                "almacen": almacen,
                "copecrea": legajo,
                "operario": operario,
                "operacion": operacion,
                "primer_mov_dt": fh_dt,
                "ultimo_mov_dt": fh_dt,
                "lineas": 0,
                "cantidad_total": 0.0,
                "peso_total": 0.0,
                "pallets": set(),
                "seg_total": 0.0,
                "prev_dt": None,
            }
            grouped[key] = current

        current["lineas"] += 1
        current["cantidad_total"] += cantidad
        current["peso_total"] += peso
        if pallet:
            current["pallets"].add(pallet)
        if fh_dt:
            if not current["primer_mov_dt"] or fh_dt < current["primer_mov_dt"]:
                current["primer_mov_dt"] = fh_dt
            if not current["ultimo_mov_dt"] or fh_dt > current["ultimo_mov_dt"]:
                current["ultimo_mov_dt"] = fh_dt
            if current["prev_dt"] is not None:
                current["seg_total"] += max((fh_dt - current["prev_dt"]).total_seconds(), 0.0)
            current["prev_dt"] = fh_dt

    for current in grouped.values():
        primer = current["primer_mov_dt"]
        ultimo = current["ultimo_mov_dt"]
        minutos_activos = round(max(((ultimo - primer).total_seconds() / 60), 0.0), 1) if primer and ultimo else 0.0
        hs_totales = round(current["seg_total"] / 3600, 2) if current["seg_total"] > 0 else 0.0
        cantidad_hora = round(current["cantidad_total"] / hs_totales, 2) if hs_totales > 0 else 0.0
        kg_hora = round(current["peso_total"] / hs_totales, 2) if hs_totales > 0 else 0.0
        estado = "ONLINE" if ultimo and (now_dt - ultimo).total_seconds() <= 600 else "INACTIVO"
        if current["copecrea"]:
            if estado == "ONLINE":
                operarios_online.add(current["copecrea"])
        normalized_rows.append(
            {
                "almacen": current["almacen"],
                "copecrea": current["copecrea"],
                "operario": current["operario"],
                "operacion": current["operacion"],
                "primer_mov": primer.strftime("%Y-%m-%d %H:%M:%S") if primer else "",
                "ultimo_mov": ultimo.strftime("%Y-%m-%d %H:%M:%S") if ultimo else "",
                "minutos_activos": minutos_activos,
                "lineas": current["lineas"],
                "cantidad_total": round(current["cantidad_total"], 2),
                "peso_total": round(current["peso_total"], 2),
                "pallets_distintos": len(current["pallets"]),
                "hs_totales": hs_totales,
                "cantidad_hora": cantidad_hora,
                "kg_hora": kg_hora,
                "estado": estado,
            }
        )

    normalized_rows.sort(
        key=lambda item: (
            item["almacen"],
            item["copecrea"],
            item["operacion"],
        )
    )
    logger.info(
        "[productividad-online] Agregado listo: %s filas resumen, %s movimientos detalle, %s operaciones configuradas",
        len(normalized_rows),
        len(normalized_detail_rows),
        len(allowed_operations),
    )

    return {
        "fecha": fecha,
        "turno": _turn_label(turno_key),
        "turno_key": turno_key,
        "fecha_desde": fecha_desde,
        "fecha_hasta": fecha_hasta,
        "rows": normalized_rows,
        "detail_rows": normalized_detail_rows,
        "summary": {
            "filas": len(normalized_rows),
            "operarios_unicos": len(operarios_unicos),
            "online": len(operarios_online),
            "inactivos": len(operarios_unicos - operarios_online),
            "almacenes": len(almacenes),
            "operaciones": len(operaciones),
            "source_name": source_name,
            "turno_finalizado": turno_finalizado,
        },
        "cache": {
            "source_name": source_name,
            "online_cache_hit": source_name == "sqlite_cache",
            "turno_finalizado": turno_finalizado,
        },
        "filters": {
            "almacenes": sorted(almacenes),
            "operaciones": sorted(operaciones),
            "estados": ["ONLINE", "INACTIVO"],
        },
    }
