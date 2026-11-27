"""
VigIA - Novedades CD / RRHH.

Importa archivos fuente del proceso RRHH y expone reportes operativos.
RRHH solo deja los Excels; VigIA normaliza, guarda y filtra por permisos.
"""
from __future__ import annotations

import json
import hashlib
import io
import re
import shutil
import sqlite3
import subprocess
import tempfile
import asyncio
import csv
import logging
import os
import time as time_module
import traceback
import unicodedata
from contextlib import suppress
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import aiosqlite
from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from db.schema import DB_PATH
from db.paths import resolve_db_path
from db.auth import attach_auth_db, auth_db
from routers.auth_local import current_auth
from utils.usage_log import write_usage_event

try:
    from openpyxl import load_workbook
except Exception:  # pragma: no cover
    load_workbook = None

try:
    import xlrd
except Exception:  # pragma: no cover
    xlrd = None


router = APIRouter(prefix="/api/rrhh", tags=["rrhh-novedades"])
control_presencia_router = APIRouter(prefix="/api/control-presencia", tags=["control-presencia"])
logger = logging.getLogger("vigia.rrhh_novedades")
SQLITE_BUSY_TIMEOUT_SECONDS = int(os.getenv("VIGIA_SQLITE_BUSY_TIMEOUT_SECONDS", "60") or "60")
SQLITE_BUSY_TIMEOUT_MS = SQLITE_BUSY_TIMEOUT_SECONDS * 1000

SOURCE_ROOT = Path(__file__).parent.parent / "Docs" / "Panel_Choferes" / "PROCESADOS"
DEFAULT_RRHH_IMPORT_LOG_DIR = Path(__file__).parent.parent / "logs" / "rrhh_importaciones"
ROOT_DIR = Path(__file__).parent.parent
AUSENCIAS_GESTION_DB_PATH = resolve_db_path("VIGIA_AUSENTISMO_DB_PATH", "ausentismo.db", ROOT_DIR)
DEFAULT_RRHH_LOGISTIC_WINDOWS_PATH = ROOT_DIR / "config" / "rrhh_jornadas_logisticas.json"
JAVA_HELPER_SRC = ROOT_DIR / "scripts" / "OracleProductividadQuery.java"
JAVA_BUILD_DIR = ROOT_DIR / "scripts" / "java_build"
FULL_ACCESS_ROLES = {"admin", "rrhh"}
IMPORT_ROLES = {"admin", "rrhh"}
RRHH_SCOPE_MODULE = "novedades_cd"
PROGRAMMED_ABSENCE_CODES = {
    "77", "119", "155", "222", "285", "295", "384", "387", "433", "440", "441",
    "450", "470", "474", "475", "476", "477", "478", "479", "493", "1285", "1440",
    "8285", "8310", "8333", "8440", "8444",
}
HOME_OFFICE_CODE = "159"
_rrhh_import_lock: asyncio.Lock | None = None
_rrhh_monitor_task: asyncio.Task | None = None
_rrhh_monitor_stop: asyncio.Event | None = None
_rrhh_oracle_scheduler_task: asyncio.Task | None = None
_rrhh_oracle_scheduler_stop: asyncio.Event | None = None
_rrhh_oracle_scheduler_last_attempt: str | None = None
_rrhh_oracle_scheduler_retry_after: datetime | None = None
_rrhh_monitor_seen: dict[str, tuple[int, int, float]] = {}
_rrhh_monitor_last_state: str | None = None
RRHH_IMPORT_LOG_HEADERS = (
    "fecha_hora",
    "batch_key",
    "importado_por",
    "modo_importacion",
    "tipo_archivo",
    "archivo",
    "filas_excel",
    "filas_insertadas",
    "estado",
    "detalle",
)
ACTIVIDAD_STANDARD_HEADERS = [
    "division",
    "subdivision",
    "sector",
    "legajo",
    "empleado",
    "grupo_profesional",
    "area_de_personal",
    "fecha",
    "dia",
    "horario",
    "pausa",
    "aus_pres",
    "motivo",
    "comida",
    "entrada",
    "p1_ini",
    "p1_fin",
    "mas",
    "salida",
    "hs_trab",
    "hs_50",
    "hs_extras_autoriz",
    "hs_100",
    "recargo_50",
    "hs_fer",
    "rec_noct",
    "adic_frio",
    "tarde",
    "viajes_equiv",
    "rec_noct_2",
    "hs_garant",
]
REAL_SANCIONES = (
    "Amonestación",
    "Anotaciones Especiales",
    "Llamada de Atención Escrita",
    "Suspensión",
)


def _scheduled_day_sql(alias: str = "a") -> str:
    return (
        f"(COALESCE({alias}.ausentismo_contabiliza,0) = 1 "
        f"OR COALESCE({alias}.horas_teoricas,0) > 0 "
        f"OR TRIM(COALESCE({alias}.ingreso_teorico,'')) <> '')"
    )


class ImportFolderRequest(BaseModel):
    folder_path: str | None = None
    batch_key: str | None = None
    force: bool = False


class ImportOracleActividadRequest(BaseModel):
    fecha_operativa: date | None = None
    force: bool = True


class FuncionCatalogoRequest(BaseModel):
    descripcion: str


class FuncionCambioRequest(BaseModel):
    legajos: list[str]
    funcion: str
    fecha_inicio: date
    fecha_fin: date | None = None
    motivo: str
    conflicto: str = "omitir"


ACTIVIDAD_INSERT_COLUMNS = (
    "batch_id", "legajo", "empleado", "fecha", "division", "subdivision", "sector",
    "grupo_profesional", "area_personal", "dia", "pausa", "horario",
    "horario_teorico", "ingreso_teorico", "salida_teorica", "horas_teoricas",
    "aus_pres_codigo", "aus_pres_codigo_norm", "ausentismo_tratamiento", "ausentismo_tipo",
    "ausentismo_clasificacion", "ausentismo_contabiliza", "ausentismo_regla",
    "motivo", "comida", "entrada", "p1_ini", "p1_fin", "mas", "salida", "hs_trab",
    "hs_ext_realiz", "hs_50_autorizadas", "hs_100", "recargo_50", "recargo_100",
    "rec_noct", "hs_fer", "tarde", "viajes_equiv", "es_gerencia",
    "origen_dato", "source_file", "source_key", "updated_at", "raw_json",
)


class FuncionCambioCancelRequest(BaseModel):
    motivo: str


class LegajeroExportRequest(BaseModel):
    rows: list[dict[str, Any]]


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "si", "on"}


def _env_int(name: str, default: int, *, minimum: int | None = None, maximum: int | None = None) -> int:
    try:
        value = int(os.getenv(name, str(default)).strip())
    except (TypeError, ValueError):
        value = default
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def _env_path(name: str, default: Path | None = None) -> Path | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    return Path(raw).expanduser()


def _francos_fecha_inicial() -> str:
    raw = os.getenv("RRHH_FRANCOS_FECHA_INICIAL", "2026-05-26").strip()
    return _to_date(raw) or "2026-05-26"


def _francos_fecha_desde_archivo(path: Path) -> tuple[str, str]:
    name = path.stem
    patterns = (
        r"(?<!\d)(\d{1,2})[._-](\d{1,2})[._-](\d{4})(?!\d)",
        r"(?<!\d)(\d{4})[._-](\d{1,2})[._-](\d{1,2})(?!\d)",
    )
    for idx, pattern in enumerate(patterns):
        match = re.search(pattern, name)
        if not match:
            continue
        try:
            if idx == 0:
                day, month, year = (int(part) for part in match.groups())
            else:
                year, month, day = (int(part) for part in match.groups())
            return date(year, month, day).isoformat(), "nombre_archivo"
        except ValueError:
            pass
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).date().isoformat(), "fecha_modificacion_archivo"
    except OSError:
        return _francos_fecha_inicial(), "configuracion"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _norm(value: Any) -> str:
    return str(value or "").strip()


def _norm_legajo(value: Any) -> str:
    text = _norm(value)
    if not text:
        return ""
    if re.fullmatch(r"\d+(?:\.0)?", text):
        text = text.split(".", 1)[0]
    stripped = text.lstrip("0")
    return stripped or "0"


def _norm_codigo(value: Any) -> str:
    text = _norm(value)
    if not text:
        return ""
    if re.fullmatch(r"\d+(?:\.0)?", text):
        text = text.split(".", 1)[0]
    stripped = text.lstrip("0")
    return stripped or "0"


def _norm_key(value: Any) -> str:
    value = _norm(value).lower()
    value = (
        value.replace("á", "a").replace("é", "e").replace("í", "i")
        .replace("ó", "o").replace("ú", "u").replace("ñ", "n")
        .replace("ä", "a")
    )
    return re.sub(r"[^a-z0-9]+", "_", value).strip("_")


def _to_float(value: Any) -> float:
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = _norm(value).replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return 0.0


def _to_hours(value: Any) -> float:
    if value is None or value == "":
        return 0.0
    if isinstance(value, datetime):
        return value.hour + value.minute / 60 + value.second / 3600
    if isinstance(value, time):
        return value.hour + value.minute / 60 + value.second / 3600
    if isinstance(value, (int, float)):
        return float(value)
    text = _norm(value).replace(",", ".")
    if not text:
        return 0.0
    match = re.match(r"^(-?\d{1,4}):(\d{2})(?::(\d{2}))?$", text)
    if match:
        sign = -1 if match.group(1).startswith("-") else 1
        hours = abs(int(match.group(1)))
        minutes = int(match.group(2))
        seconds = int(match.group(3) or 0)
        return sign * (hours + minutes / 60 + seconds / 3600)
    return _to_float(text)


def _pick_value(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = data.get(key)
        if value is not None and value != "":
            return value
    return None


def _to_date(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = _norm(value)
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(text[:10], fmt).date().isoformat()
        except ValueError:
            pass
    return text


def _to_datetime(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return datetime.combine(value, time()).strftime("%Y-%m-%d %H:%M:%S")
    text = _norm(value)
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M:%S", "%d.%m.%Y %H:%M:%S"):
        try:
            return datetime.strptime(text[:19], fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    return text


def _to_time_text(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.strftime("%H:%M:%S")
    if isinstance(value, time):
        return value.strftime("%H:%M:%S")
    text = _norm(value)
    return text or None


def _time_minus_minutes(value: Any, minutes: Any) -> str:
    text = _norm(value)
    if not text:
        return ""
    try:
        mins = int(round(float(minutes or 0)))
    except (TypeError, ValueError):
        mins = 0
    if mins <= 0:
        return text[:5] if re.match(r"^\d{1,2}:\d{2}", text) else text
    try:
        base = datetime.strptime(text[:8] if len(text) >= 8 else text[:5], "%H:%M:%S" if len(text) >= 8 else "%H:%M")
    except ValueError:
        return ""
    return (base - timedelta(minutes=mins)).strftime("%H:%M")


def _is_schedule_text(value: Any) -> bool:
    text = _norm(value)
    if not text:
        return False
    return bool(re.search(r"\bhs\b|\d+\s*\+\s*\d+|libre", text, re.IGNORECASE))


def _split_activity_schedule_code(data: dict[str, Any]) -> tuple[str, str, str]:
    first = _norm(data.get("horario"))
    second = _norm(data.get("pausa"))
    if _is_schedule_text(first) and not _is_schedule_text(second):
        return second, first, second
    if _is_schedule_text(second) and not _is_schedule_text(first):
        return first, second, first
    return first, first if _is_schedule_text(first) else second if _is_schedule_text(second) else "", second


def _parse_schedule(value: Any) -> dict[str, Any]:
    text = re.sub(r"\s+", " ", _norm(value)).strip()
    if not text or re.search(r"\blibre\b", text, re.IGNORECASE):
        return {"descripcion": text, "inicio": "", "fin": "", "horas": 0.0}
    time_match = re.search(r"(\d{1,2}):(\d{2})", text)
    hour_only_match = None if time_match else re.search(r"\b(\d{1,2})\s*hs\b", text, re.IGNORECASE)
    if not time_match and not hour_only_match:
        return {"descripcion": text, "inicio": "", "fin": "", "horas": 0.0}
    duration_part = text[:time_match.start()] if time_match else text[:hour_only_match.start()]
    numbers = [float(num.replace(",", ".")) for num in re.findall(r"\d+(?:[,.]\d+)?", duration_part)]
    hours = sum(numbers) if "+" in duration_part else (numbers[0] if numbers else 0.0)
    start_minutes = int((time_match or hour_only_match).group(1)) * 60 + (int(time_match.group(2)) if time_match else 0)
    if hours <= 0:
        return {
            "descripcion": text,
            "inicio": f"{start_minutes // 60:02d}:{start_minutes % 60:02d}",
            "fin": "",
            "horas": 0.0,
        }
    end_minutes = (start_minutes + int(round(hours * 60))) % (24 * 60)
    return {
        "descripcion": text,
        "inicio": f"{start_minutes // 60:02d}:{start_minutes % 60:02d}",
        "fin": f"{end_minutes // 60:02d}:{end_minutes % 60:02d}",
        "horas": hours,
    }


def _json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return value.strftime("%H:%M:%S")
    return value


def _raw_json(headers: list[str], row: list[Any]) -> str:
    return json.dumps(
        {headers[i]: _json_value(row[i]) if i < len(row) else None for i in range(len(headers))},
        ensure_ascii=False,
    )


def _unique_headers(values: list[Any]) -> list[str]:
    seen: dict[str, int] = {}
    out = []
    for idx, value in enumerate(values):
        key = _norm_key(value) or f"col_{idx + 1}"
        count = seen.get(key, 0)
        seen[key] = count + 1
        out.append(key if count == 0 else f"{key}_{count + 1}")
    return out


def _is_gerencia(row: dict[str, Any]) -> int:
    haystack = " ".join(
        _norm(row.get(key))
        for key in (
            "desc_funcion",
            "desc_posicion",
            "desc_unidad_organizativa",
            "desc_sector_generico",
            "grupo_profesional",
        )
    ).upper()
    return 1 if any(token in haystack for token in ("GEREN", "JEF", "JEFE", "JEFAT")) else 0


PERSONA_MASTER_FIELDS = (
    "legajo", "nombre", "empresa", "division_personal", "sucursal",
    "unidad_organizativa", "desc_unidad_organizativa", "sector_generico",
    "desc_sector_generico", "clave_funcion", "desc_funcion", "posicion",
    "desc_posicion", "grupo_personal", "desc_grupo_personal", "area_personal",
    "desc_area_personal", "area_nomina", "clase_contrato", "desc_tipo_contrato",
    "regla_plan_horario", "jubilado", "centro_coste", "fecha_ingreso",
    "fecha_baja", "antiguedad_anios", "antiguedad_meses", "antiguedad_dias",
    "proveedor", "razon_social", "es_gerencia", "raw_json",
)


def _persona_hash(item: dict[str, Any]) -> str:
    data = {key: item.get(key) for key in PERSONA_MASTER_FIELDS if key != "raw_json"}
    encoded = json.dumps(data, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _read_xlsx(path: Path, sheet: str | None = None) -> list[list[Any]]:
    if load_workbook is None:
        raise RuntimeError("openpyxl no esta disponible para leer archivos .xlsx.")
    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb[sheet] if sheet else wb.worksheets[0]
        return [list(row) for row in ws.iter_rows(values_only=True)]
    finally:
        wb.close()


def _read_zipped_excel_with_legacy_extension(path: Path, sheet: str | None = None) -> list[list[Any]]:
    with tempfile.TemporaryDirectory() as tmp:
        copied = Path(tmp) / f"{path.stem}.xlsx"
        shutil.copy2(path, copied)
        return _read_xlsx(copied, sheet)


def _read_xls(path: Path, sheet: str | None = None) -> list[list[Any]]:
    with open(path, "rb") as fh:
        sample = fh.read(512)
        if sample[:2] == b"PK":
            return _read_zipped_excel_with_legacy_extension(path, sheet)

    if xlrd is not None:
        try:
            book = xlrd.open_workbook(str(path))
            ws = book.sheet_by_name(sheet) if sheet else book.sheet_by_index(0)
            rows: list[list[Any]] = []
            for r in range(ws.nrows):
                out = []
                for c in range(ws.ncols):
                    cell = ws.cell(r, c)
                    if cell.ctype == xlrd.XL_CELL_DATE:
                        out.append(xlrd.xldate_as_datetime(cell.value, book.datemode))
                    else:
                        out.append(cell.value)
                rows.append(out)
            return rows
        except Exception:
            if b"\t" in sample or b";" in sample:
                return _read_delimited_legacy_xls(path, sample)
            raise

    converter = shutil.which("soffice") or shutil.which("libreoffice")
    if converter:
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(
                [converter, "--headless", "--convert-to", "xlsx", "--outdir", tmp, str(path)],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            converted = Path(tmp) / f"{path.stem}.xlsx"
            if not converted.exists():
                raise RuntimeError(f"No se pudo convertir {path.name} a .xlsx.")
            return _read_xlsx(converted, sheet)

    raise RuntimeError(
        f"{path.name} es .xls legado. Instala xlrd>=2.0.1 o LibreOffice para importarlo."
    )


def _read_delimited_legacy_xls(path: Path, sample: bytes | None = None) -> list[list[Any]]:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "cp1252", "latin1"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("latin1", errors="replace")
    delimiter = "\t" if (sample or raw[:512]).count(b"\t") >= (sample or raw[:512]).count(b";") else ";"
    return [row for row in csv.reader(text.splitlines(), delimiter=delimiter)]


def _read_workbook_rows(path: Path, sheet: str | None = None) -> list[list[Any]]:
    suffix = path.suffix.lower()
    if suffix == ".xls":
        return _read_xls(path, sheet)
    return _read_xlsx(path, sheet)


def _find_latest_folder() -> Path:
    if not SOURCE_ROOT.exists():
        raise RuntimeError(f"No existe la carpeta {SOURCE_ROOT}.")
    folders = [p for p in SOURCE_ROOT.iterdir() if p.is_dir()]
    if not folders:
        raise RuntimeError(f"No hay carpetas mensuales en {SOURCE_ROOT}.")
    return max(folders, key=lambda p: p.stat().st_mtime)


def _pick_files(folder: Path, patterns: list[str], exclude: list[str] | None = None) -> list[Path]:
    exclude = [item.lower() for item in (exclude or [])]
    candidates: list[Path] = []
    for pattern in patterns:
        candidates.extend(folder.glob(pattern))
    unique = {
        p.resolve(): p for p in candidates
        if p.is_file()
        and p.suffix.lower() in {".xlsx", ".xls"}
        and not p.name.startswith("~$")
        and not any(token in p.name.lower() for token in exclude)
    }
    return sorted(unique.values(), key=lambda p: (p.stat().st_mtime, p.name.lower()))


def _pick_file(folder: Path, patterns: list[str], exclude: list[str] | None = None) -> Path | None:
    candidates = _pick_files(folder, patterns, exclude)
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def _excel_files(folder: Path) -> list[Path]:
    return sorted(
        [
            p for p in folder.iterdir()
            if p.is_file()
            and p.suffix.lower() in {".xlsx", ".xls"}
            and not p.name.startswith("~$")
        ],
        key=lambda p: (p.stat().st_mtime, p.name.lower()),
    )


def _split_tabbed_activity_row(row: list[Any]) -> list[str] | None:
    if not row or len(row) != 1 or not isinstance(row[0], str) or "\t" not in row[0]:
        return None
    return str(row[0]).split("\t")


def _looks_like_tabbed_activity_row(row: list[Any]) -> bool:
    parts = _split_tabbed_activity_row(row)
    if not parts or len(parts) < 10:
        return False
    return bool(_norm_legajo(parts[3] if len(parts) > 3 else "") and _to_date(parts[7] if len(parts) > 7 else None))


def _is_tabbed_activity_workbook(rows: list[list[Any]]) -> bool:
    sample = rows[:200]
    candidates = sum(1 for row in sample if _split_tabbed_activity_row(row))
    valid = sum(1 for row in sample if _looks_like_tabbed_activity_row(row))
    return valid >= 5 and valid >= max(3, candidates // 2)


def _normalized_activity_rows(path: Path) -> tuple[list[list[Any]], str]:
    rows = _read_workbook_rows(path)
    if _is_tabbed_activity_workbook(rows):
        normalized = [ACTIVIDAD_STANDARD_HEADERS]
        for row in rows:
            parts = _split_tabbed_activity_row(row)
            if parts and _looks_like_tabbed_activity_row(row):
                normalized.append(parts)
        return normalized, "formato_tabulado_en_celda"
    return rows, "formato_tabla"


def _detect_file_kind(path: Path) -> str | None:
    try:
        rows = _read_workbook_rows(path)
    except Exception:
        return None
    if not rows:
        return None
    if _is_tabbed_activity_workbook(rows):
        return "actividad"
    for row in rows[:5]:
        headers = set(_unique_headers(row))
        if {"legajo", "fecha"}.issubset(headers) and ("empleado" in headers or "sector" in headers):
            return "actividad"
        if {"legajo", "nombre_del_empleado_o_candidato"}.issubset(headers) or {"legajo", "desc_funcion", "desc_posicion"}.issubset(headers):
            return "legajero"
        if {"legajo_apellido_y_nombre", "fecha_fichada"}.issubset(headers):
            return "fichadas"
        if {"legajo", "apellido_y_nombre"}.issubset(headers) and ("causa_sancion" in headers or "descripcion_causa" in headers):
            return "sanciones"
        legajo_headers = {"legajo", "numero_de_personal", "nro_personal", "numero_personal"}
        saldo_headers = {"saldo", "saldo_francos", "francos", "dias", "dias_franco", "cuenta_corriente", "resto_global"}
        if headers.intersection(legajo_headers) and headers.intersection(saldo_headers):
            return "francos"
    return None


def _stringify_files(files: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in files.items():
        if isinstance(value, list):
            if value:
                out[key] = [str(item) for item in value]
        elif value is not None:
            out[key] = str(value)
    return out


def _as_paths(files: dict[str, Any], key: str) -> list[Path]:
    value = files.get(key)
    if value is None:
        return []
    if isinstance(value, list):
        return [Path(item) for item in value]
    return [Path(value)]


def _headers_match_kind(headers: set[str], kind: str) -> bool:
    if kind == "actividad":
        return {"legajo", "fecha"}.issubset(headers) and ("empleado" in headers or "sector" in headers)
    if kind == "legajero":
        return {"legajo", "nombre_del_empleado_o_candidato"}.issubset(headers) or {"legajo", "desc_funcion", "desc_posicion"}.issubset(headers)
    if kind == "fichadas":
        return {"legajo_apellido_y_nombre", "fecha_fichada"}.issubset(headers)
    if kind == "sanciones":
        return {"legajo", "apellido_y_nombre"}.issubset(headers) and ("causa_sancion" in headers or "descripcion_causa" in headers)
    if kind == "francos":
        legajo_headers = {"legajo", "numero_de_personal", "nro_personal", "numero_personal"}
        saldo_headers = {"saldo", "saldo_francos", "francos", "dias", "dias_franco", "cuenta_corriente", "resto_global"}
        return bool(headers.intersection(legajo_headers) and headers.intersection(saldo_headers))
    if kind == "codigos_ausentismo":
        return "cod_ausentismo" in headers or "codigo" in headers or "codigo_normalizado" in headers
    return False


def _header_index_for_kind(rows: list[list[Any]], kind: str) -> int:
    for idx, row in enumerate(rows[:5]):
        if _headers_match_kind(set(_unique_headers(row)), kind):
            return idx
    if kind == "fichadas" and rows:
        return 1 if len(rows) > 1 and _norm_key(rows[0][0] if rows[0] else "") != "ubicacion" else 0
    return 0


def _excel_data_rows(path: Path, kind: str) -> int:
    if kind == "codigos_ausentismo":
        total = 0
        for sheet in ("No Controlado", "Controlado"):
            try:
                rows = _read_workbook_rows(path, sheet)
            except Exception:
                continue
            if rows:
                total += max(len(rows) - 1, 0)
        return total
    try:
        if kind == "actividad":
            rows, _format = _normalized_activity_rows(path)
        else:
            rows = _read_workbook_rows(path)
    except Exception:
        return 0
    if not rows:
        return 0
    header_idx = _header_index_for_kind(rows, kind)
    return max(len(rows) - header_idx - 1, 0)


def _detect_files(folder: Path) -> dict[str, Any]:
    actividad_files = _pick_files(folder, ["*Actividad*.xlsx", "*ACTIVIDAD*.XLS", "*ACTIVIDAD*.xls"], ["full_base"])
    sanciones_files = _pick_files(folder, ["*SANCIONES*.xlsx", "*SANCIONES*.XLS", "*Sanciones*.xls"])
    files = {
        "actividad": actividad_files[-1] if actividad_files else None,
        "actividad_files": actividad_files,
        "fichadas": _pick_file(folder, ["*Fichadas*.xlsx", "*FICHADAS*.XLS", "*FICHADAS*.xls"]),
        "legajero": _pick_file(folder, ["*Legajero*.xlsx", "*LEGAJERO*.XLS", "*LEGAJERO*.xls"]),
        "sanciones": _pick_file(folder, ["*SANCIONES*.xlsx", "*SANCIONES*.XLS", "*Sanciones*.xls"]),
        "sanciones_files": sanciones_files,
        "codigos_ausentismo": _pick_file(folder, ["*Codigos_Ausentismo*.xlsx", "*Codigos_Ausentismo*.xls"]),
        "francos": _pick_file(folder, ["*Francos*.xlsx", "*FRANCOS*.XLS", "*Francos*.xls", "*francos*.xlsx", "*francos*.xls"]),
    }

    known_paths = {p.resolve() for value in files.values() for p in (value if isinstance(value, list) else [value]) if p}
    for path in _excel_files(folder):
        if path.resolve() in known_paths:
            continue
        kind = _detect_file_kind(path)
        if kind == "actividad":
            files["actividad_files"].append(path)
            files["actividad"] = path
        elif kind == "legajero" and not files.get("legajero"):
            files["legajero"] = path
        elif kind == "fichadas" and not files.get("fichadas"):
            files["fichadas"] = path
        elif kind == "sanciones":
            files["sanciones_files"].append(path)
            files["sanciones"] = path
        elif kind == "francos" and not files.get("francos"):
            files["francos"] = path

    if not any(files.get(key) for key in ("actividad", "legajero", "fichadas", "sanciones", "codigos_ausentismo", "francos")):
        raise RuntimeError(f"No se detectaron archivos RRHH compatibles en {folder}.")
    return _stringify_files(files)


def _row_dict(headers: list[str], row: list[Any]) -> dict[str, Any]:
    return {headers[i]: row[i] if i < len(row) else None for i in range(len(headers))}


def _sync_personas_master(cur: sqlite3.Cursor, batch_id: int, items: list[dict[str, Any]]) -> dict[str, int]:
    now = _now()
    stats = {"altas": 0, "modificaciones": 0, "bajas": 0, "reactivaciones": 0, "sin_cambios": 0}
    current_by_legajo = {item["legajo"]: item for item in items}
    seen_legajos = set(current_by_legajo)

    cur.execute("SELECT * FROM rrhh_personas")
    existing = {row["legajo"]: dict(row) for row in cur.fetchall()}

    for legajo, item in current_by_legajo.items():
        item_hash = _persona_hash(item)
        row = existing.get(legajo)
        if row is None:
            cur.execute(
                """
                INSERT INTO rrhh_personas (
                    legajo, nombre, empresa, division_personal, sucursal,
                    unidad_organizativa, desc_unidad_organizativa, sector_generico,
                    desc_sector_generico, clave_funcion, desc_funcion, posicion,
                    desc_posicion, grupo_personal, desc_grupo_personal, area_personal,
                    desc_area_personal, area_nomina, clase_contrato, desc_tipo_contrato,
                    regla_plan_horario, jubilado, centro_coste, fecha_ingreso, fecha_baja,
                    antiguedad_anios, antiguedad_meses, antiguedad_dias, proveedor,
                    razon_social, es_gerencia, active, first_seen_batch_id,
                    last_seen_batch_id, last_changed_batch_id, first_seen_at,
                    last_seen_at, data_hash, change_count, raw_json, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                tuple(item.get(key) for key in PERSONA_MASTER_FIELDS[:-1])
                + (1, batch_id, batch_id, batch_id, now, now, item_hash, 1, item["raw_json"], now),
            )
            cur.execute(
                """
                INSERT INTO rrhh_personas_changes (batch_id, legajo, change_type, old_json, new_json)
                VALUES (?, ?, 'alta', NULL, ?)
                """,
                (batch_id, legajo, item["raw_json"]),
            )
            stats["altas"] += 1
            continue

        if row.get("data_hash") == item_hash and int(row.get("active") or 0) == 1:
            cur.execute(
                "UPDATE rrhh_personas SET last_seen_batch_id = ?, last_seen_at = ?, updated_at = ? WHERE legajo = ?",
                (batch_id, now, now, legajo),
            )
            stats["sin_cambios"] += 1
            continue

        change_type = "reactivacion" if int(row.get("active") or 0) == 0 else "modificacion"
        cur.execute(
            """
            UPDATE rrhh_personas
            SET nombre = ?, empresa = ?, division_personal = ?, sucursal = ?,
                unidad_organizativa = ?, desc_unidad_organizativa = ?, sector_generico = ?,
                desc_sector_generico = ?, clave_funcion = ?, desc_funcion = ?, posicion = ?,
                desc_posicion = ?, grupo_personal = ?, desc_grupo_personal = ?, area_personal = ?,
                desc_area_personal = ?, area_nomina = ?, clase_contrato = ?, desc_tipo_contrato = ?,
                regla_plan_horario = ?, jubilado = ?, centro_coste = ?, fecha_ingreso = ?,
                fecha_baja = ?, antiguedad_anios = ?, antiguedad_meses = ?, antiguedad_dias = ?,
                proveedor = ?, razon_social = ?, es_gerencia = ?, active = 1,
                last_seen_batch_id = ?, last_changed_batch_id = ?, last_seen_at = ?,
                deactivated_at = NULL, data_hash = ?, change_count = change_count + 1,
                raw_json = ?, updated_at = ?
            WHERE legajo = ?
            """,
            tuple(item.get(key) for key in PERSONA_MASTER_FIELDS[1:-1])
            + (batch_id, batch_id, now, item_hash, item["raw_json"], now, legajo),
        )
        cur.execute(
            """
            INSERT INTO rrhh_personas_changes (batch_id, legajo, change_type, old_json, new_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (batch_id, legajo, change_type, row.get("raw_json"), item["raw_json"]),
        )
        stats["reactivaciones" if change_type == "reactivacion" else "modificaciones"] += 1

    for legajo, row in existing.items():
        if legajo in seen_legajos or int(row.get("active") or 0) == 0:
            continue
        cur.execute(
            """
            UPDATE rrhh_personas
            SET active = 0, last_changed_batch_id = ?, deactivated_at = ?, updated_at = ?,
                change_count = change_count + 1
            WHERE legajo = ?
            """,
            (batch_id, now, now, legajo),
        )
        cur.execute(
            """
            INSERT INTO rrhh_personas_changes (batch_id, legajo, change_type, old_json, new_json)
            VALUES (?, ?, 'baja', ?, NULL)
            """,
            (batch_id, legajo, row.get("raw_json")),
        )
        stats["bajas"] += 1

    return stats


def _import_legajero(cur: sqlite3.Cursor, batch_id: int, path: Path) -> dict[str, int]:
    rows = _read_workbook_rows(path)
    headers = _unique_headers(rows[0])
    inserted = 0
    gerencia_by_legajo: dict[str, int] = {}
    payload = []
    master_items: list[dict[str, Any]] = []
    for row in rows[1:]:
        data = _row_dict(headers, row)
        legajo = _norm_legajo(data.get("legajo"))
        if not legajo:
            continue
        item = {
            "legajo": legajo,
            "nombre": _norm(data.get("nombre_del_empleado_o_candidato")),
            "empresa": _norm(data.get("empresa")),
            "division_personal": _norm(data.get("division_de_personal")),
            "sucursal": _norm(data.get("suc")),
            "unidad_organizativa": _norm(data.get("unidad_organizativa")),
            "desc_unidad_organizativa": _norm(data.get("desc_unid_organiz")),
            "sector_generico": _norm(data.get("sector_generico")),
            "desc_sector_generico": _norm(data.get("descrip_sector_generico")),
            "clave_funcion": _norm(data.get("clave_de_funcion")),
            "desc_funcion": _norm(data.get("desc_funcion")),
            "posicion": _norm(data.get("posicion")),
            "desc_posicion": _norm(data.get("desc_posicion")),
            "grupo_personal": _norm(data.get("grupo_de_personal")),
            "desc_grupo_personal": _norm(data.get("desc_grupo_de_personal")),
            "area_personal": _norm(data.get("area_de_personal")),
            "desc_area_personal": _norm(data.get("desc_area_de_personal")),
            "area_nomina": _norm(data.get("area_nomina")),
            "clase_contrato": _norm(data.get("clase_contrato")),
            "desc_tipo_contrato": _norm(data.get("desc_tipo_contrato")),
            "regla_plan_horario": _norm(data.get("regla_plan_hor_trab")),
            "jubilado": _norm(data.get("jubilado")),
            "centro_coste": _norm(data.get("centro_de_coste")),
            "fecha_ingreso": _to_date(data.get("fecha_de_ingreso")),
            "fecha_baja": _to_date(data.get("fecha_de_baja")),
            "antiguedad_anios": _to_float(data.get("antiguedad_anos")),
            "antiguedad_meses": _to_float(data.get("antiguedad_meses")),
            "antiguedad_dias": _to_float(data.get("antiguedad_dias")),
            "proveedor": _norm(data.get("proveedor")),
            "razon_social": _norm(data.get("razon_social")),
            "raw_json": _raw_json(headers, row),
        }
        es_gerencia = _is_gerencia(item)
        item["es_gerencia"] = es_gerencia
        gerencia_by_legajo[legajo] = es_gerencia
        master_items.append(item)
        payload.append((
            batch_id, item["legajo"], item["nombre"], item["empresa"], item["division_personal"],
            item["sucursal"], item["unidad_organizativa"], item["desc_unidad_organizativa"],
            item["sector_generico"], item["desc_sector_generico"], item["clave_funcion"],
            item["desc_funcion"], item["posicion"], item["desc_posicion"], item["grupo_personal"],
            item["desc_grupo_personal"], item["area_personal"], item["desc_area_personal"],
            item["fecha_ingreso"], item["fecha_baja"], item["proveedor"], item["razon_social"],
            item["raw_json"], es_gerencia,
        ))
        inserted += 1
    cur.executemany(
        """
        INSERT OR REPLACE INTO rrhh_legajero (
            batch_id, legajo, nombre, empresa, division_personal, sucursal,
            unidad_organizativa, desc_unidad_organizativa, sector_generico,
            desc_sector_generico, clave_funcion, desc_funcion, posicion,
            desc_posicion, grupo_personal, desc_grupo_personal, area_personal,
            desc_area_personal, fecha_ingreso, fecha_baja, proveedor, razon_social,
            raw_json, es_gerencia
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        payload,
    )
    master_stats = _sync_personas_master(cur, batch_id, master_items)
    return {"inserted": inserted, "gerencia_map": gerencia_by_legajo, **master_stats}


def _actividad_placeholders() -> str:
    return ", ".join("?" for _ in ACTIVIDAD_INSERT_COLUMNS)


def _insert_actividad_payload(
    cur: sqlite3.Cursor,
    payload: list[tuple[Any, ...]],
    *,
    source: str,
) -> dict[str, int]:
    if not payload:
        return {"inserted": 0, "updated": 0, "skipped_existing_oracle": 0}
    now_text = _now()
    inserted_payload: list[tuple[Any, ...]] = []
    updated = 0
    skipped_existing_oracle = 0
    oracle_keys: set[tuple[str, str]] = set()
    if source != "oracle_auto":
        cur.execute(
            "SELECT legajo, fecha FROM rrhh_actividad_diaria WHERE origen_dato = 'oracle_auto'"
        )
        oracle_keys = {
            (_norm_legajo(row["legajo"]), _to_date(row["fecha"]))
            for row in cur.fetchall()
            if _norm_legajo(row["legajo"]) and _to_date(row["fecha"])
        }
    for item in payload:
        data = dict(zip(ACTIVIDAD_INSERT_COLUMNS, item))
        legajo = _norm_legajo(data.get("legajo"))
        fecha = _to_date(data.get("fecha"))
        if not legajo or not fecha:
            continue
        if source == "oracle_auto":
            data["updated_at"] = now_text
            inserted_payload.append(tuple(data[column] for column in ACTIVIDAD_INSERT_COLUMNS))
        else:
            if (legajo, fecha) in oracle_keys:
                skipped_existing_oracle += 1
                continue
            data["updated_at"] = now_text
            inserted_payload.append(tuple(data[column] for column in ACTIVIDAD_INSERT_COLUMNS))
    if source == "oracle_auto" and inserted_payload:
        keys_by_date: dict[str, set[str]] = {}
        for item in inserted_payload:
            data = dict(zip(ACTIVIDAD_INSERT_COLUMNS, item))
            keys_by_date.setdefault(_to_date(data["fecha"]) or "", set()).add(_norm_legajo(data["legajo"]))
        for fecha, legajos in keys_by_date.items():
            clean_keys = sorted(key for key in legajos if key)
            for start in range(0, len(clean_keys), 800):
                chunk = clean_keys[start:start + 800]
                placeholders = ", ".join("?" for _ in chunk)
                cur.execute(
                    f"""
                    SELECT DISTINCT LTRIM(legajo, '0') legajo
                    FROM rrhh_actividad_diaria
                    WHERE fecha = ? AND LTRIM(legajo, '0') IN ({placeholders})
                    """,
                    (fecha, *chunk),
                )
                updated += len({row["legajo"] for row in cur.fetchall() if row["legajo"]})
                cur.execute(
                    f"""
                    DELETE FROM rrhh_actividad_diaria
                    WHERE fecha = ? AND LTRIM(legajo, '0') IN ({placeholders})
                    """,
                    (fecha, *chunk),
                )
    if inserted_payload:
        columns = ", ".join(ACTIVIDAD_INSERT_COLUMNS)
        cur.executemany(
            f"""
            INSERT INTO rrhh_actividad_diaria ({columns})
            VALUES ({_actividad_placeholders()})
            """,
            inserted_payload,
        )
    return {
        "inserted": len(inserted_payload),
        "updated": updated,
        "skipped_existing_oracle": skipped_existing_oracle,
    }


def _import_actividad(
    cur: sqlite3.Cursor,
    batch_id: int,
    path: Path,
    gerencia: dict[str, int],
    uo_sector_map: dict[str, str] | None = None,
    seen: set[tuple[str, str]] | None = None,
    codes: dict[str, dict[str, str]] | None = None,
    no_count_patterns: list[str] | None = None,
) -> dict[str, int]:
    rows, _activity_format = _normalized_activity_rows(path)
    headers = _unique_headers(rows[0])
    payload = []
    seen = seen if seen is not None else set()
    uo_sector_map = uo_sector_map or {}
    codes = codes or {}
    no_count_patterns = no_count_patterns or []
    for row in rows[1:]:
        data = _row_dict(headers, row)
        legajo = _norm_legajo(data.get("legajo"))
        fecha = _to_date(data.get("fecha"))
        if not legajo or not fecha:
            continue
        dedupe_key = (legajo, fecha)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        sector = _norm(data.get("sector"))
        aus_pres = _norm(data.get("aus_pres"))
        motivo = _norm(data.get("motivo"))
        horario, horario_teorico_raw, pausa = _split_activity_schedule_code(data)
        horario_info = _parse_schedule(horario_teorico_raw)
        aus_info = _classify_ausentismo(aus_pres, motivo, horario_teorico_raw, codes, no_count_patterns)
        payload.append((
            batch_id, legajo, _norm(data.get("empleado")), fecha,
            _norm(data.get("division")), _norm(data.get("subdivision")), uo_sector_map.get(sector, sector),
            _norm(data.get("grupo_profesional")), _norm(data.get("area_de_personal")),
            _norm(data.get("dia")), pausa, horario,
            horario_info["descripcion"], horario_info["inicio"], horario_info["fin"], horario_info["horas"],
            aus_pres, aus_info["codigo_norm"], aus_info["tratamiento"], aus_info["tipo"],
            aus_info["clasificacion"], aus_info["contabiliza"], aus_info["regla"],
            motivo, _norm(data.get("comida")),
            _to_time_text(data.get("entrada")), _to_time_text(data.get("p1_ini")),
            _to_time_text(data.get("p1_fin")), _norm(data.get("mas")), _to_time_text(data.get("salida")),
            _to_hours(data.get("hs_trab")), _to_hours(_pick_value(data, "hs_ext_realiz", "hs_50")),
            _to_hours(_pick_value(data, "hs_50_autorizadas", "hs_extras_autoriz")),
            _to_hours(data.get("hs_100")),
            _to_hours(data.get("recargo_50")), _to_hours(data.get("recargo_100")),
            _to_hours(data.get("rec_noct")), _to_hours(data.get("hs_fer")),
            _to_hours(data.get("tarde")), _to_float(data.get("viajes_equiv")),
            gerencia.get(legajo, 0),
            "excel", path.name, f"excel:{path.name}", None, _raw_json(headers, row),
        ))
    return _insert_actividad_payload(cur, payload, source="excel")


def _unidad_sector_map(cur: sqlite3.Cursor, batch_id: int) -> dict[str, str]:
    cur.execute(
        """
        SELECT unidad_organizativa, desc_sector_generico, COUNT(*) c
        FROM rrhh_legajero
        WHERE batch_id = ?
          AND TRIM(COALESCE(unidad_organizativa,'')) <> ''
          AND TRIM(COALESCE(desc_sector_generico,'')) <> ''
        GROUP BY unidad_organizativa, desc_sector_generico
        ORDER BY unidad_organizativa, c DESC
        """,
        (batch_id,),
    )
    out: dict[str, str] = {}
    for row in cur.fetchall():
        out.setdefault(row["unidad_organizativa"], row["desc_sector_generico"])
    return out


def _load_ausentismo_classifier(cur: sqlite3.Cursor, batch_id: int) -> tuple[dict[str, dict[str, str]], list[str]]:
    cur.execute(
        """
        SELECT codigo_normalizado, descripcion, tratamiento, tipo_ausentismo
        FROM rrhh_codigos_ausentismo_maestro
        WHERE active = 1
        """
    )
    codes = {
        row["codigo_normalizado"]: {
            "descripcion": row["descripcion"] or "",
            "tratamiento": row["tratamiento"] or "",
            "tipo": row["tipo_ausentismo"] or "",
        }
        for row in cur.fetchall()
        if row["codigo_normalizado"]
    }
    if not codes:
        cur.execute(
            """
            SELECT codigo_normalizado, descripcion, tratamiento, tipo_ausentismo
            FROM rrhh_codigos_ausentismo
            WHERE batch_id = ?
            """,
            (batch_id,),
        )
        codes = {
            row["codigo_normalizado"]: {
                "descripcion": row["descripcion"] or "",
                "tratamiento": row["tratamiento"] or "",
                "tipo": row["tipo_ausentismo"] or "",
            }
            for row in cur.fetchall()
            if row["codigo_normalizado"]
        }
    cur.execute(
        """
        SELECT patron
        FROM rrhh_ausentismo_reglas
        WHERE (batch_id = ? OR batch_id IS NULL)
          AND active = 1
          AND clasificacion = 'NO CONSIDERAR'
        """,
        (batch_id,),
    )
    patterns = [row["patron"].upper() for row in cur.fetchall() if row["patron"]]
    for pattern in ("VACACION", "VACAC", "FRANCO", "DESCANSO", "LIBRE", "FERIADO NO", "NO CONVOCADO"):
        if pattern not in patterns:
            patterns.append(pattern)
    return codes, patterns


def _classify_ausentismo(codigo: Any, motivo: Any, horario: Any, codes: dict[str, dict[str, str]], no_count_patterns: list[str]) -> dict[str, Any]:
    codigo_text = _norm(codigo)
    codigo_norm = _norm_codigo(codigo_text)
    motivo_text = _norm(motivo)
    motivo_haystack = motivo_text.upper()
    horario_haystack = _norm(horario).upper()
    if not codigo_norm or codigo_norm == "0":
        return {
            "codigo_norm": codigo_norm,
            "tratamiento": "",
            "tipo": "",
            "clasificacion": "SIN NOVEDAD",
            "contabiliza": 0,
            "regla": "",
        }
    motivo_no_count = any(pattern and pattern in motivo_haystack for pattern in no_count_patterns)
    horario_no_count = any(pattern and pattern in horario_haystack for pattern in no_count_patterns)
    if codigo_norm == "666" or motivo_no_count or (horario_no_count and not motivo_text):
        return {
            "codigo_norm": codigo_norm,
            "tratamiento": "",
            "tipo": "",
            "clasificacion": "NO CONSIDERAR",
            "contabiliza": 0,
            "regla": "codigo_666" if codigo_norm == "666" else ("motivo_no_considerar" if motivo_no_count else "horario_no_considerar"),
        }
    info = codes.get(codigo_norm)
    if info:
        tipo = info["tipo"] or "SIN TIPO"
        return {
            "codigo_norm": codigo_norm,
            "tratamiento": info["tratamiento"],
            "tipo": tipo,
            "clasificacion": tipo,
            "contabiliza": 1 if tipo in {"CONTROLADO", "NO CONTROLADO"} else 0,
            "regla": "codigo_maestro",
        }
    return {
        "codigo_norm": codigo_norm,
        "tratamiento": "",
        "tipo": "",
        "clasificacion": "SIN CLASIFICAR",
        "contabiliza": 0,
        "regla": "codigo_no_maestro",
    }


def _import_actividad_files(cur: sqlite3.Cursor, batch_id: int, paths: list[Path], gerencia: dict[str, int]) -> int:
    total, _details = _import_actividad_files_detailed(cur, batch_id, paths, gerencia)
    return total


def _import_actividad_files_detailed(cur: sqlite3.Cursor, batch_id: int, paths: list[Path], gerencia: dict[str, int]) -> tuple[int, list[dict[str, Any]]]:
    seen: set[tuple[str, str]] = set()
    uo_sector_map = _unidad_sector_map(cur, batch_id)
    codes, no_count_patterns = _load_ausentismo_classifier(cur, batch_id)
    total = 0
    details: list[dict[str, Any]] = []
    for path in sorted(paths, key=lambda item: item.stat().st_mtime if item.exists() else 0, reverse=True):
        stats = _import_actividad(cur, batch_id, path, gerencia, uo_sector_map, seen, codes, no_count_patterns)
        inserted = int(stats.get("inserted") or 0)
        total += inserted
        _rows, activity_format = _normalized_activity_rows(path)
        detail_parts = [activity_format]
        if stats.get("skipped_existing_oracle"):
            detail_parts.append(f"ignoradas_por_oracle={stats['skipped_existing_oracle']}")
        details.append({
            "path": path,
            "kind": "actividad",
            "excel_rows": _excel_data_rows(path, "actividad"),
            "inserted_rows": inserted,
            "detail": "; ".join(part for part in detail_parts if part),
            "skipped_existing_oracle": int(stats.get("skipped_existing_oracle") or 0),
        })
    return total, details


def _parse_legajo_nombre(value: Any) -> tuple[str, str]:
    text = _norm(value)
    if " - " in text:
        legajo, nombre = text.split(" - ", 1)
        return _norm_legajo(legajo), _norm(nombre)
    return _norm_legajo(text), ""


def _import_fichadas(cur: sqlite3.Cursor, batch_id: int, path: Path, gerencia: dict[str, int]) -> int:
    rows = _read_workbook_rows(path)
    header_idx = 1 if rows and _norm_key(rows[0][0] if rows[0] else "") != "ubicacion" else 0
    headers = _unique_headers(rows[header_idx])
    payload = []
    for row in rows[header_idx + 1:]:
        data = _row_dict(headers, row)
        legajo, nombre = _parse_legajo_nombre(data.get("legajo_apellido_y_nombre"))
        fh = _to_datetime(data.get("fecha_fichada"))
        fecha = _to_date(data.get("fecha_fichada"))
        if not legajo or not fh or not fecha:
            continue
        payload.append((
            batch_id, legajo, nombre, fh, fecha, fh[11:19],
            _norm(data.get("sentido")), _norm(data.get("ubicacion")),
            _norm(data.get("origen")), _norm(data.get("destino")),
            _norm(data.get("tipo_lectura")), gerencia.get(legajo, 0), _raw_json(headers, row),
        ))
    cur.executemany(
        """
        INSERT INTO rrhh_fichadas (
            batch_id, legajo, empleado, fecha_fichada, fecha, hora, sentido,
            ubicacion, origen, destino, tipo_lectura, es_gerencia, raw_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        payload,
    )
    return len(payload)


def _merge_sancion_detalle(left: Any, right: Any) -> str:
    first = _norm(left)
    second = _norm(right)
    if not first:
        merged = second
    elif not second:
        merged = first
    elif re.search(r"\d$", first) and re.match(r"^\d{1,2}:", second):
        merged = first + second
    elif re.search(r"[A-ZÁÉÍÓÚÑ]{1,4}$", first) and re.match(r"^[A-ZÁÉÍÓÚÑ]{2,}", second):
        merged = first + second
    elif re.search(r"[-/([{]$", first):
        merged = first + second
    else:
        merged = f"{first} {second}"
    merged = re.sub(r"(\d{1,2}:\d{2})([A-ZÁÉÍÓÚÑ])", r"\1 \2", merged)
    merged = re.sub(r"\bCO\s+MUNICO\b", "COMUNICO", merged, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", merged).strip()


def _import_sanciones(
    cur: sqlite3.Cursor,
    batch_id: int,
    path: Path,
    gerencia: dict[str, int],
    seen: set[tuple[str, str | None, str | None, str, str, str]] | None = None,
) -> int:
    rows = _read_workbook_rows(path)
    headers = _unique_headers(rows[0])
    payload = []
    seen = seen if seen is not None else set()
    for row in rows[1:]:
        data = _row_dict(headers, row)
        legajo = _norm_legajo(data.get("legajo"))
        if not legajo:
            continue
        detalle = _merge_sancion_detalle(data.get("detalle"), data.get("detalle_2"))
        inicio = _to_date(data.get("inicio"))
        fin = _to_date(data.get("fin"))
        cod = _norm(data.get("cod"))
        creacion = _to_date(data.get("creacion"))
        descripcion = _norm(data.get("descripcion"))
        dedupe_key = (legajo, inicio, fin, cod, creacion or "", descripcion)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        payload.append((
            batch_id, legajo, _norm(data.get("apellido_y_nombre")),
            inicio, fin, cod,
            creacion, descripcion, detalle,
            _norm(data.get("ausentismo")), _norm(data.get("desc_ausentismo")),
            _norm(data.get("causa_sancion")), _norm(data.get("descripcion_causa")),
            _norm(data.get("u_o_sancion")), _norm(data.get("descripcion_u_o_san")),
            gerencia.get(legajo, 0), _raw_json(headers, row),
        ))
    cur.executemany(
        """
        INSERT INTO rrhh_sanciones (
            batch_id, legajo, nombre, inicio, fin, cod, creacion, descripcion,
            detalle, ausentismo, desc_ausentismo, causa_sancion, descripcion_causa,
            unidad_organizativa, desc_unidad_organizativa, es_gerencia, raw_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        payload,
    )
    return len(payload)


def _import_sanciones_files(cur: sqlite3.Cursor, batch_id: int, paths: list[Path], gerencia: dict[str, int]) -> int:
    total, _details = _import_sanciones_files_detailed(cur, batch_id, paths, gerencia)
    return total


def _import_sanciones_files_detailed(cur: sqlite3.Cursor, batch_id: int, paths: list[Path], gerencia: dict[str, int]) -> tuple[int, list[dict[str, Any]]]:
    seen: set[tuple[str, str | None, str | None, str, str, str]] = set()
    total = 0
    details: list[dict[str, Any]] = []
    for path in paths:
        inserted = _import_sanciones(cur, batch_id, path, gerencia, seen)
        total += inserted
        details.append({"path": path, "kind": "sanciones", "excel_rows": _excel_data_rows(path, "sanciones"), "inserted_rows": inserted})
    return total, details


def _import_codigos(cur: sqlite3.Cursor, batch_id: int, path: Path) -> dict[str, int]:
    total = 0
    reglas = 0
    seen_codes: set[str] = set()
    for sheet in ("No Controlado", "Controlado"):
        rows = _read_workbook_rows(path, sheet)
        headers = _unique_headers(rows[0])
        payload = []
        master_payload = []
        for row in rows[1:]:
            data = _row_dict(headers, row)
            codigo = _norm(data.get("cod_ausentismo"))
            codigo_norm = _norm_codigo(codigo)
            if not codigo_norm:
                continue
            seen_codes.add(codigo_norm)
            descripcion = _norm(data.get("descripcion"))
            tratamiento = _norm(data.get("tratamiento"))
            tipo = _norm(data.get("tipo_ausentismo"))
            raw = _raw_json(headers, row)
            payload.append((
                batch_id, codigo, codigo_norm, descripcion, tratamiento, tipo, sheet, raw,
            ))
            master_payload.append((
                codigo_norm, codigo, descripcion, tratamiento, tipo, sheet,
                batch_id, batch_id, _now(), raw,
            ))
        cur.executemany(
            """
            INSERT OR REPLACE INTO rrhh_codigos_ausentismo (
                batch_id, codigo, codigo_normalizado, descripcion, tratamiento,
                tipo_ausentismo, source_sheet, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            payload,
        )
        cur.executemany(
            """
            INSERT INTO rrhh_codigos_ausentismo_maestro (
                codigo_normalizado, codigo_original, descripcion, tratamiento,
                tipo_ausentismo, source_sheet, first_seen_batch_id,
                last_seen_batch_id, updated_at, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(codigo_normalizado) DO UPDATE SET
                codigo_original = excluded.codigo_original,
                descripcion = excluded.descripcion,
                tratamiento = excluded.tratamiento,
                tipo_ausentismo = excluded.tipo_ausentismo,
                source_sheet = excluded.source_sheet,
                active = 1,
                last_seen_batch_id = excluded.last_seen_batch_id,
                updated_at = excluded.updated_at,
                raw_json = excluded.raw_json
            """,
            master_payload,
        )
        total += len(payload)
    if seen_codes:
        placeholders = ", ".join("?" for _ in seen_codes)
        cur.execute(
            f"UPDATE rrhh_codigos_ausentismo_maestro SET active = 0, updated_at = ? WHERE codigo_normalizado NOT IN ({placeholders})",
            (_now(), *seen_codes),
        )

    try:
        rows = _read_workbook_rows(path, "Notas")
    except Exception:
        rows = []
    if rows:
        headers = _unique_headers(rows[0])
        payload = []
        for row in rows[1:]:
            data = _row_dict(headers, row)
            raw_values = [_norm(value) for value in row if _norm(value)]
            if not raw_values:
                continue
            patron = _norm(data.get("tipo_ausentismo")) or (raw_values[1] if len(raw_values) > 1 else raw_values[0])
            if not patron:
                continue
            payload.append((
                batch_id, "MOTIVO_CONTIENE", patron.upper(), "NO CONSIDERAR",
                0, "Notas", _raw_json(headers, row),
            ))
        cur.executemany(
            """
            INSERT OR REPLACE INTO rrhh_ausentismo_reglas (
                batch_id, regla_tipo, patron, clasificacion, contabiliza, source_sheet, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            payload,
        )
        reglas += len(payload)
    macro_payload = [
        (batch_id, "MOTIVO_CONTIENE", pattern, "NO CONSIDERAR", 0, "macro_default", "{}")
        for pattern in ("VACACION", "VACAC", "FRANCO", "DESCANSO", "LIBRE", "FERIADO NO", "NO CONVOCADO")
    ]
    macro_payload.append((batch_id, "CODIGO_IGUAL", "666", "NO CONSIDERAR", 0, "macro_default", "{}"))
    cur.executemany(
        """
        INSERT OR REPLACE INTO rrhh_ausentismo_reglas (
            batch_id, regla_tipo, patron, clasificacion, contabiliza, source_sheet, raw_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        macro_payload,
    )
    reglas += len(macro_payload)
    return {"codigos": total, "reglas": reglas}


def _first_present(data: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = data.get(key)
        if value is not None and value != "":
            return value
    return None


def _first_present_or_col(data: dict[str, Any], row: list[Any], keys: tuple[str, ...], col_idx: int) -> Any:
    value = _first_present(data, keys)
    if value is not None and value != "":
        return value
    return row[col_idx] if col_idx < len(row) else None


def _ensure_francos_inicial_schema(cur: sqlite3.Cursor) -> None:
    columns = {row[1] for row in cur.execute("PRAGMA table_info(rrhh_francos_inicial)").fetchall()}
    for column_name, column_type in {
        "derecho": "REAL NOT NULL DEFAULT 0",
        "disfrute": "REAL NOT NULL DEFAULT 0",
        "fecha_corte_origen": "TEXT",
    }.items():
        if column_name not in columns:
            cur.execute(f"ALTER TABLE rrhh_francos_inicial ADD COLUMN {column_name} {column_type}")


def _import_francos_inicial(cur: sqlite3.Cursor, path: Path, imported_by: str) -> int:
    _ensure_francos_inicial_schema(cur)
    rows = _read_workbook_rows(path)
    if not rows:
        return 0
    header_idx = 0
    for idx, row in enumerate(rows[:5]):
        keys = set(_unique_headers(row))
        legajo_headers = {"legajo", "numero_de_personal", "nro_personal", "numero_personal"}
        saldo_headers = {"saldo", "saldo_francos", "francos", "dias", "dias_franco", "cuenta_corriente", "resto_global"}
        if keys.intersection(legajo_headers) and keys.intersection(saldo_headers):
            header_idx = idx
            break
    headers = _unique_headers(rows[header_idx])
    payload = []
    now = _now()
    legajo_keys = ("legajo", "numero_de_personal", "nro_personal", "numero_personal")
    saldo_keys = ("saldo_francos", "saldo", "francos", "dias", "dias_franco", "cuenta_corriente", "saldo_actual", "resto_global")
    derecho_keys = ("derecho",)
    disfrute_keys = ("disfrute",)
    nombre_keys = ("nombre", "empleado", "apellido_y_nombre", "nombre_del_empleado_o_candidato")
    fecha_keys = ("fecha_corte", "fecha", "corte", "fecha_saldo")
    fecha_archivo, fecha_origen = _francos_fecha_desde_archivo(path)
    for row in rows[header_idx + 1:]:
        data = _row_dict(headers, row)
        legajo = _norm_legajo(_first_present_or_col(data, row, legajo_keys, 2))
        if not legajo:
            continue
        fecha_corte = _to_date(_first_present(data, fecha_keys))
        payload.append((
            legajo,
            _norm(_first_present(data, nombre_keys)),
            _to_float(_first_present_or_col(data, row, saldo_keys, 8)),
            fecha_corte or fecha_archivo,
            _to_float(_first_present_or_col(data, row, derecho_keys, 9)),
            _to_float(_first_present_or_col(data, row, disfrute_keys, 10)),
            "columna_excel" if fecha_corte else fecha_origen,
            str(path),
            _raw_json(headers, row),
            imported_by,
            now,
        ))
    cur.execute("DELETE FROM rrhh_francos_inicial")
    cur.executemany(
        """
        INSERT INTO rrhh_francos_inicial (
            legajo, nombre, saldo_inicial, fecha_corte, derecho, disfrute,
            fecha_corte_origen, source_file, raw_json, imported_by, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(legajo) DO UPDATE SET
            nombre = excluded.nombre,
            saldo_inicial = excluded.saldo_inicial,
            fecha_corte = excluded.fecha_corte,
            derecho = excluded.derecho,
            disfrute = excluded.disfrute,
            fecha_corte_origen = excluded.fecha_corte_origen,
            source_file = excluded.source_file,
            raw_json = excluded.raw_json,
            imported_by = excluded.imported_by,
            updated_at = excluded.updated_at
        """,
        payload,
    )
    return len(payload)


def _cleanup_rrhh_orphans(cur: sqlite3.Cursor) -> None:
    for table in (
        "rrhh_legajero",
        "rrhh_actividad_diaria",
        "rrhh_fichadas",
        "rrhh_sanciones",
        "rrhh_codigos_ausentismo",
        "rrhh_ausentismo_reglas",
        "rrhh_personas_changes",
    ):
        cur.execute(
            f"DELETE FROM {table} WHERE batch_id NOT IN (SELECT batch_id FROM rrhh_import_batches)"
        )


def _latest_complete_batch_with_legajero(cur: sqlite3.Cursor, exclude_batch_id: int | None = None) -> int | None:
    params: list[Any] = []
    exclude_sql = ""
    if exclude_batch_id is not None:
        exclude_sql = "AND b.batch_id <> ?"
        params.append(exclude_batch_id)
    cur.execute(
        f"""
        SELECT b.batch_id
        FROM rrhh_import_batches b
        WHERE b.status = 'complete'
          {exclude_sql}
          AND EXISTS (SELECT 1 FROM rrhh_legajero l WHERE l.batch_id = b.batch_id)
        ORDER BY b.imported_at DESC, b.batch_id DESC
        LIMIT 1
        """,
        params,
    )
    row = cur.fetchone()
    return int(row["batch_id"]) if row else None


def _copy_legajero_from_batch(cur: sqlite3.Cursor, target_batch_id: int, source_batch_id: int) -> dict[str, Any]:
    cur.execute(
        """
        INSERT OR REPLACE INTO rrhh_legajero (
            batch_id, legajo, nombre, empresa, division_personal, sucursal,
            unidad_organizativa, desc_unidad_organizativa, sector_generico,
            desc_sector_generico, clave_funcion, desc_funcion, posicion,
            desc_posicion, grupo_personal, desc_grupo_personal, area_personal,
            desc_area_personal, fecha_ingreso, fecha_baja, proveedor, razon_social,
            raw_json, es_gerencia
        )
        SELECT ?, legajo, nombre, empresa, division_personal, sucursal,
            unidad_organizativa, desc_unidad_organizativa, sector_generico,
            desc_sector_generico, clave_funcion, desc_funcion, posicion,
            desc_posicion, grupo_personal, desc_grupo_personal, area_personal,
            desc_area_personal, fecha_ingreso, fecha_baja, proveedor, razon_social,
            raw_json, es_gerencia
        FROM rrhh_legajero
        WHERE batch_id = ?
        """,
        (target_batch_id, source_batch_id),
    )
    inserted = int(cur.rowcount or 0)
    cur.execute(
        "SELECT legajo, COALESCE(es_gerencia, 0) es_gerencia FROM rrhh_legajero WHERE batch_id = ?",
        (target_batch_id,),
    )
    gerencia_map = {row["legajo"]: int(row["es_gerencia"] or 0) for row in cur.fetchall()}
    return {
        "inserted": inserted,
        "gerencia_map": gerencia_map,
        "altas": 0,
        "modificaciones": 0,
        "bajas": 0,
        "reactivaciones": 0,
        "sin_cambios": inserted,
        "referencia_batch_id": source_batch_id,
    }


def _delete_rrhh_batch_children(cur: sqlite3.Cursor, batch_id: int) -> None:
    for column in ("first_seen_batch_id", "last_seen_batch_id", "last_changed_batch_id"):
        cur.execute(
            f"UPDATE rrhh_personas SET {column} = NULL WHERE {column} = ?",
            (batch_id,),
        )
    for column in ("first_seen_batch_id", "last_seen_batch_id"):
        cur.execute(
            f"UPDATE rrhh_codigos_ausentismo_maestro SET {column} = NULL WHERE {column} = ?",
            (batch_id,),
        )
    for table in (
        "rrhh_legajero",
        "rrhh_actividad_diaria",
        "rrhh_fichadas",
        "rrhh_sanciones",
        "rrhh_codigos_ausentismo",
        "rrhh_ausentismo_reglas",
        "rrhh_personas_changes",
    ):
        cur.execute(f"DELETE FROM {table} WHERE batch_id = ?", (batch_id,))


def _rrhh_quality_warnings(cur: sqlite3.Cursor, batch_id: int, limit: int = 25) -> dict[str, Any]:
    cur.execute(
        """
        SELECT legajo, COALESCE(NULLIF(TRIM(nombre), ''), 'Sin nombre') nombre,
               COALESCE(NULLIF(TRIM(desc_posicion), ''), NULLIF(TRIM(desc_funcion), ''), '') referencia
        FROM rrhh_legajero
        WHERE batch_id = ?
          AND (
            TRIM(COALESCE(desc_sector_generico, '')) = ''
            OR TRIM(COALESCE(desc_funcion, '')) = ''
          )
        ORDER BY legajo
        LIMIT ?
        """,
        (batch_id, limit),
    )
    legajero_rows = [dict(row) for row in cur.fetchall()]
    cur.execute(
        """
        SELECT COUNT(*) c
        FROM rrhh_legajero
        WHERE batch_id = ?
          AND (
            TRIM(COALESCE(desc_sector_generico, '')) = ''
            OR TRIM(COALESCE(desc_funcion, '')) = ''
          )
        """,
        (batch_id,),
    )
    legajero_count = int(cur.fetchone()["c"] or 0)
    cur.execute(
        """
        SELECT a.legajo,
               COALESCE(NULLIF(TRIM(l.nombre), ''), NULLIF(TRIM(a.empleado), ''), 'Sin nombre') nombre,
               COUNT(*) registros,
               SUM(CASE WHEN COALESCE(a.ausentismo_contabiliza, 0) = 1 THEN 1 ELSE 0 END) ausencias
        FROM rrhh_actividad_diaria a
        LEFT JOIN rrhh_legajero l ON l.batch_id = a.batch_id AND l.legajo = a.legajo
        WHERE a.batch_id = ?
          AND COALESCE(NULLIF(TRIM(l.desc_sector_generico), ''), NULLIF(TRIM(a.sector), '')) IS NULL
        GROUP BY a.legajo, nombre
        ORDER BY ausencias DESC, registros DESC, a.legajo
        LIMIT ?
        """,
        (batch_id, limit),
    )
    activity_rows = [dict(row) for row in cur.fetchall()]
    cur.execute(
        """
        SELECT COUNT(DISTINCT a.legajo) legajos, COUNT(*) registros
        FROM rrhh_actividad_diaria a
        LEFT JOIN rrhh_legajero l ON l.batch_id = a.batch_id AND l.legajo = a.legajo
        WHERE a.batch_id = ?
          AND COALESCE(NULLIF(TRIM(l.desc_sector_generico), ''), NULLIF(TRIM(a.sector), '')) IS NULL
        """,
        (batch_id,),
    )
    activity_count = dict(cur.fetchone())
    return {
        "legajero_sin_sector_o_cargo": legajero_count,
        "legajero_sin_sector_o_cargo_muestra": legajero_rows,
        "actividad_sin_sector_legajos": int(activity_count.get("legajos") or 0),
        "actividad_sin_sector_registros": int(activity_count.get("registros") or 0),
        "actividad_sin_sector_muestra": activity_rows,
    }


def _import_folder_sync(folder: Path, batch_key: str, imported_by: str, force: bool) -> dict[str, Any]:
    logger.info("Monitor RRHH: lote %s iniciando detección de archivos.", batch_key)
    files = _detect_files(folder)
    logger.info("Monitor RRHH: lote %s archivos detectados: %s.", batch_key, _stringify_files(files))
    import_mode = "error"
    import_log_details: list[dict[str, Any]] = []
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    cur = conn.cursor()
    try:
        logger.info("Monitor RRHH: lote %s iniciando transacción de base de datos.", batch_key)
        _cleanup_rrhh_orphans(cur)
        cur.execute("SELECT batch_id FROM rrhh_import_batches WHERE batch_key = ?", (batch_key,))
        existing = cur.fetchone()
        if existing and not force:
            raise RuntimeError(f"El lote {batch_key} ya existe. Usar force=true para reimportar.")
        existing_batch_id = int(existing["batch_id"]) if existing else None
        reference_legajero_batch_id = None
        if not files.get("legajero"):
            reference_legajero_batch_id = _latest_complete_batch_with_legajero(cur, existing_batch_id)
        if existing:
            _delete_rrhh_batch_children(cur, existing_batch_id)
            cur.execute("DELETE FROM rrhh_import_batches WHERE batch_id = ?", (existing_batch_id,))
        cur.execute(
            """
            INSERT INTO rrhh_import_batches (batch_key, source_dir, imported_by, status, files_json)
            VALUES (?, ?, ?, 'running', ?)
            """,
            (batch_key, str(folder), imported_by, json.dumps(files, ensure_ascii=False)),
        )
        batch_id = int(cur.lastrowid)
        import_mode = "completo"
        if files.get("legajero"):
            legajero_path = Path(files["legajero"])
            logger.info("Monitor RRHH: lote %s importando legajero %s.", batch_key, legajero_path.name)
            legajero_info = _import_legajero(cur, batch_id, legajero_path)
            logger.info("Monitor RRHH: lote %s legajero finalizado (%s registros).", batch_key, legajero_info.get("inserted", 0))
            import_log_details.append({"path": legajero_path, "kind": "legajero", "excel_rows": _excel_data_rows(legajero_path, "legajero"), "inserted_rows": legajero_info["inserted"]})
        elif reference_legajero_batch_id:
            legajero_info = _copy_legajero_from_batch(cur, batch_id, reference_legajero_batch_id)
            import_mode = "parcial_con_legajero_referencia"
        else:
            legajero_info = {
                "inserted": 0,
                "gerencia_map": {},
                "altas": 0,
                "modificaciones": 0,
                "bajas": 0,
                "reactivaciones": 0,
                "sin_cambios": 0,
                "referencia_batch_id": None,
            }
            import_mode = "parcial_sin_legajero"
        gerencia_map = legajero_info["gerencia_map"]
        if files.get("codigos_ausentismo"):
            codigos_path = Path(files["codigos_ausentismo"])
            logger.info("Monitor RRHH: lote %s importando códigos de ausentismo %s.", batch_key, codigos_path.name)
            codigos_info = _import_codigos(cur, batch_id, codigos_path)
            import_log_details.append({"path": codigos_path, "kind": "codigos_ausentismo", "excel_rows": _excel_data_rows(codigos_path, "codigos_ausentismo"), "inserted_rows": codigos_info["codigos"]})
        else:
            codigos_info = {"codigos": 0, "reglas": 0}
        if files.get("francos"):
            francos_path = Path(files["francos"])
            logger.info("Monitor RRHH: lote %s importando francos %s.", batch_key, francos_path.name)
            francos_inicial = _import_francos_inicial(cur, francos_path, imported_by)
            import_log_details.append({"path": francos_path, "kind": "francos", "excel_rows": _excel_data_rows(francos_path, "francos"), "inserted_rows": francos_inicial})
        else:
            francos_inicial = 0
        actividad_paths = _as_paths(files, "actividad_files")
        sanciones_paths = _as_paths(files, "sanciones_files")
        logger.info("Monitor RRHH: lote %s importando actividad (%s archivo(s)).", batch_key, len(actividad_paths))
        actividad_total, actividad_details = _import_actividad_files_detailed(cur, batch_id, actividad_paths, gerencia_map) if actividad_paths else (0, [])
        logger.info("Monitor RRHH: lote %s actividad finalizada (%s registros).", batch_key, actividad_total)
        import_log_details.extend(actividad_details)
        if files.get("fichadas"):
            fichadas_path = Path(files["fichadas"])
            logger.info("Monitor RRHH: lote %s importando fichadas %s.", batch_key, fichadas_path.name)
            fichadas_total = _import_fichadas(cur, batch_id, fichadas_path, gerencia_map)
            logger.info("Monitor RRHH: lote %s fichadas finalizadas (%s registros).", batch_key, fichadas_total)
            import_log_details.append({"path": fichadas_path, "kind": "fichadas", "excel_rows": _excel_data_rows(fichadas_path, "fichadas"), "inserted_rows": fichadas_total})
        else:
            fichadas_total = 0
        sanciones_total, sanciones_details = _import_sanciones_files_detailed(cur, batch_id, sanciones_paths, gerencia_map) if sanciones_paths else (0, [])
        logger.info("Monitor RRHH: lote %s sanciones finalizadas (%s registros).", batch_key, sanciones_total)
        import_log_details.extend(sanciones_details)
        summary = {
            "modo_importacion": import_mode,
            "archivos_detectados": {
                "actividad": len(actividad_paths),
                "legajero": 1 if files.get("legajero") else 0,
                "legajero_referencia_batch_id": legajero_info.get("referencia_batch_id"),
                "fichadas": 1 if files.get("fichadas") else 0,
                "sanciones": len(sanciones_paths),
                "codigos_ausentismo": 1 if files.get("codigos_ausentismo") else 0,
                "francos": 1 if files.get("francos") else 0,
            },
            "legajero": legajero_info["inserted"],
            "legajero_altas": legajero_info["altas"],
            "legajero_modificaciones": legajero_info["modificaciones"],
            "legajero_bajas": legajero_info["bajas"],
            "legajero_reactivaciones": legajero_info["reactivaciones"],
            "legajero_sin_cambios": legajero_info["sin_cambios"],
            "codigos_ausentismo": codigos_info["codigos"],
            "reglas_ausentismo": codigos_info["reglas"],
            "francos_inicial": francos_inicial,
            "actividad": actividad_total,
            "actividad_archivos": len(actividad_paths),
            "fichadas": fichadas_total,
            "sanciones": sanciones_total,
            "sanciones_archivos": len(sanciones_paths),
            "gerencia_legajos": sum(1 for value in gerencia_map.values() if value),
        }
        warnings = _rrhh_quality_warnings(cur, batch_id)
        summary["advertencias_calidad"] = warnings
        cur.execute(
            """
            UPDATE rrhh_import_batches
            SET status = 'complete', summary_json = ?, error = NULL
            WHERE batch_id = ?
            """,
            (json.dumps(summary, ensure_ascii=False), batch_id),
        )
        logger.info("Monitor RRHH: lote %s confirmando transacción.", batch_key)
        conn.commit()
        _write_rrhh_import_log([
            _import_log_entry(
                batch_key,
                imported_by,
                import_mode,
                item["kind"],
                item["path"],
                item["excel_rows"],
                item["inserted_rows"],
                "OK_SIN_FILAS_INSERTADAS" if int(item["excel_rows"] or 0) > 0 and int(item["inserted_rows"] or 0) == 0 else "OK",
                "; ".join(
                    part
                    for part in (
                        item.get("detail", ""),
                        "El archivo fue procesado pero no genero filas insertadas."
                        if int(item["excel_rows"] or 0) > 0 and int(item["inserted_rows"] or 0) == 0
                        else "",
                    )
                    if part
                ),
            )
            for item in import_log_details
        ])
        return {"batch_id": batch_id, "batch_key": batch_key, "files": files, "summary": summary}
    except Exception as exc:
        conn.rollback()
        _write_rrhh_import_log(_error_import_log_entries(files, batch_key, imported_by, str(exc)))
        raise RuntimeError(str(exc)) from exc
    finally:
        conn.close()


def _get_import_lock() -> asyncio.Lock:
    global _rrhh_import_lock
    if _rrhh_import_lock is None:
        _rrhh_import_lock = asyncio.Lock()
    return _rrhh_import_lock


async def _import_folder_locked(folder: Path, batch_key: str, imported_by: str, force: bool) -> dict[str, Any]:
    async with _get_import_lock():
        return await asyncio.to_thread(_import_folder_sync, folder, batch_key, imported_by, force)


async def _import_oracle_activity_locked(fecha_operativa: str, imported_by: str = "rrhh_oracle_scheduler", force: bool = True) -> dict[str, Any]:
    async with _get_import_lock():
        return await asyncio.to_thread(_import_oracle_activity_sync, fecha_operativa, imported_by, force)


def _watch_inbox() -> Path | None:
    return _env_path("RRHH_WATCH_INBOX", _env_path("RRHH_WATCH_FOLDER", SOURCE_ROOT))


def _watch_imported_dir(inbox: Path) -> Path:
    return _env_path("RRHH_WATCH_IMPORTED", inbox / "IMPORTADOS") or inbox / "IMPORTADOS"


def _watch_error_dir(inbox: Path) -> Path:
    return _env_path("RRHH_WATCH_ERROR", inbox / "ERROR") or inbox / "ERROR"


def _file_signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return int(stat.st_size), int(stat.st_mtime_ns)


def _stable_excel_files(folder: Path, stability_seconds: int) -> list[Path]:
    global _rrhh_monitor_seen
    now = time_module.monotonic()
    files = _excel_files(folder)
    current = {str(path.resolve()): path for path in files}
    for known in list(_rrhh_monitor_seen):
        if known not in current:
            _rrhh_monitor_seen.pop(known, None)

    stable: list[Path] = []
    for key, path in current.items():
        signature = _file_signature(path)
        if signature is None:
            _rrhh_monitor_seen.pop(key, None)
            continue
        previous = _rrhh_monitor_seen.get(key)
        if previous is None or previous[:2] != signature:
            _rrhh_monitor_seen[key] = (signature[0], signature[1], now)
            continue
        if now - previous[2] >= stability_seconds:
            stable.append(path)

    return stable if len(stable) == len(files) else []


def _make_auto_batch_key(paths: list[Path]) -> str:
    digest = hashlib.sha1(
        "|".join(
            f"{path.name}:{path.stat().st_size}:{path.stat().st_mtime_ns}"
            for path in sorted(paths, key=lambda item: item.name.lower())
            if path.exists()
        ).encode("utf-8")
    ).hexdigest()[:16]
    return f"auto_{digest}"


def _log_monitor_state(state: str, message: str, *args: Any, level: int = logging.INFO) -> None:
    """Registra cambios de estado del monitor sin repetir el mismo mensaje cada minuto."""
    global _rrhh_monitor_last_state
    if state == _rrhh_monitor_last_state:
        return
    _rrhh_monitor_last_state = state
    logger.log(level, message, *args)


def _flatten_imported_paths(files: dict[str, Any]) -> list[Path]:
    paths: list[Path] = []
    for value in files.values():
        if isinstance(value, list):
            paths.extend(Path(item) for item in value)
        elif value:
            paths.append(Path(value))
    unique: dict[str, Path] = {}
    for path in paths:
        unique[str(path.resolve())] = path
    return list(unique.values())


def _unique_destination(dest_dir: Path, name: str) -> Path:
    candidate = dest_dir / name
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    for index in range(1, 1000):
        candidate = dest_dir / f"{stem}_{index}{suffix}"
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"No se pudo generar destino unico para {name}.")


def _rrhh_import_log_dir() -> Path:
    return _env_path("RRHH_IMPORT_LOG_DIR", DEFAULT_RRHH_IMPORT_LOG_DIR) or DEFAULT_RRHH_IMPORT_LOG_DIR


def _import_log_entry(
    batch_key: str,
    imported_by: str,
    import_mode: str,
    file_kind: str,
    path: Path,
    excel_rows: int,
    inserted_rows: int,
    status: str = "OK",
    detail: str = "",
) -> dict[str, Any]:
    return {
        "fecha_hora": _now(),
        "batch_key": batch_key,
        "importado_por": imported_by,
        "modo_importacion": import_mode,
        "tipo_archivo": file_kind,
        "archivo": path.name,
        "filas_excel": int(excel_rows or 0),
        "filas_insertadas": int(inserted_rows or 0),
        "estado": status,
        "detalle": detail,
    }


def _write_rrhh_import_log(entries: list[dict[str, Any]]) -> str | None:
    if not entries:
        return None
    try:
        log_dir = _rrhh_import_log_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"Importacion{date.today().strftime('%Y%m%d')}.txt"
        needs_header = not log_path.exists() or log_path.stat().st_size == 0
        with log_path.open("a", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=RRHH_IMPORT_LOG_HEADERS, delimiter="\t", lineterminator="\n")
            if needs_header:
                writer.writeheader()
            for entry in entries:
                writer.writerow({header: entry.get(header, "") for header in RRHH_IMPORT_LOG_HEADERS})
        return str(log_path)
    except Exception as exc:
        logger.warning("No se pudo escribir log operativo RRHH: %s", exc)
        return None


def _error_import_log_entries(
    files: dict[str, Any],
    batch_key: str,
    imported_by: str,
    detail: str,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for kind, value in (
        ("actividad", files.get("actividad_files")),
        ("legajero", files.get("legajero")),
        ("fichadas", files.get("fichadas")),
        ("sanciones", files.get("sanciones_files")),
        ("codigos_ausentismo", files.get("codigos_ausentismo")),
        ("francos", files.get("francos")),
    ):
        paths = [Path(item) for item in value] if isinstance(value, list) else ([Path(value)] if value else [])
        for path in paths:
            entries.append(_import_log_entry(batch_key, imported_by, "error", kind, path, _excel_data_rows(path, kind), 0, "ERROR", detail))
    return entries


def _error_import_log_entries_for_paths(paths: list[Path], batch_key: str, imported_by: str, detail: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for path in paths:
        kind = _detect_file_kind(path) or "desconocido"
        entries.append(_import_log_entry(batch_key, imported_by, "error", kind, path, _excel_data_rows(path, kind), 0, "ERROR", detail))
    return entries


def _move_files(paths: list[Path], dest_root: Path, batch_key: str) -> list[str]:
    dest_root.mkdir(parents=True, exist_ok=True)
    moved: list[str] = []
    for path in paths:
        if not path.exists() or not path.is_file():
            continue
        dest = _unique_destination(dest_root, path.name)
        shutil.move(str(path), str(dest))
        moved.append(str(dest))
        _rrhh_monitor_seen.pop(str(path.resolve()), None)
    return moved


def _write_import_error_report(
    dest_root: Path,
    batch_key: str,
    exc: BaseException,
    source_files: list[Path],
    moved_files: list[str],
) -> str | None:
    try:
        dest_root.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        report_path = _unique_destination(dest_root, f"ERROR_TECNICO_{timestamp}_{batch_key}.log")
        lines = [
            "VigIA RRHH - error tecnico de importacion automatica",
            f"timestamp={datetime.now().isoformat(timespec='seconds')}",
            f"batch_key={batch_key}",
            f"db_path={DB_PATH}",
            f"error={type(exc).__name__}: {exc}",
            "",
            "archivos_origen:",
            *[f"- {path}" for path in source_files],
            "",
            "archivos_movidos:",
            *[f"- {path}" for path in moved_files],
            "",
            "traceback:",
            "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)),
        ]
        report_path.write_text("\n".join(lines), encoding="utf-8")
        return str(report_path)
    except Exception as report_exc:
        logger.warning("No se pudo escribir reporte tecnico RRHH para %s: %s", batch_key, report_exc)
        return None


async def _rrhh_monitor_loop() -> None:
    inbox = _watch_inbox()
    _log_monitor_state(
        f"inicio:{inbox}",
        "Monitor RRHH iniciado. Carpeta observada: %s. Importados: %s. Error: %s.",
        inbox,
        _watch_imported_dir(inbox) if inbox else None,
        _watch_error_dir(inbox) if inbox else None,
    )
    interval = _env_int("RRHH_WATCH_POLL_SECONDS", 60, minimum=10, maximum=3600)
    stability = _env_int("RRHH_WATCH_STABILITY_SECONDS", 30, minimum=5, maximum=3600)
    while _rrhh_monitor_stop is not None and not _rrhh_monitor_stop.is_set():
        try:
            inbox = _watch_inbox()
            if inbox is None or not inbox.exists() or not inbox.is_dir():
                _log_monitor_state(
                    f"inaccesible:{inbox}",
                    "Monitor RRHH: carpeta no disponible: %s",
                    inbox,
                    level=logging.WARNING,
                )
            else:
                excel_files = await asyncio.to_thread(_excel_files, inbox)
                if not excel_files:
                    _log_monitor_state(
                        f"sin_archivos:{inbox}",
                        "Monitor RRHH: no hay archivos .xlsx/.xls directamente en %s.",
                        inbox,
                        level=logging.WARNING,
                    )
                    stable_files = []
                else:
                    file_state = "|".join(
                        f"{path.name}:{path.stat().st_size}:{path.stat().st_mtime_ns}"
                        for path in excel_files
                    )
                    stable_files = await asyncio.to_thread(_stable_excel_files, inbox, stability)
                    if len(stable_files) != len(excel_files):
                        _log_monitor_state(
                            f"inestables:{file_state}",
                            "Monitor RRHH: esperando estabilidad de %s archivo(s) (%ss): %s.",
                            len(excel_files),
                            stability,
                            ", ".join(path.name for path in excel_files),
                        )
                    else:
                        _log_monitor_state(
                            f"estables:{file_state}",
                            "Monitor RRHH: archivos estables detectados: %s.",
                            ", ".join(path.name for path in stable_files),
                        )
                if stable_files:
                    batch_key = _make_auto_batch_key(stable_files)
                    logger.info("Monitor RRHH: intentando importar lote %s.", batch_key)
                    try:
                        try:
                            result = await _import_folder_locked(inbox, batch_key, "rrhh_monitor", False)
                        except RuntimeError as exc:
                            if "ya existe" not in str(exc):
                                raise
                            logger.warning("Monitor RRHH reimporta %s con force=true porque el lote ya existe.", batch_key)
                            result = await _import_folder_locked(inbox, batch_key, "rrhh_monitor", True)
                        moved = await asyncio.to_thread(
                            _move_files,
                            _flatten_imported_paths(result.get("files") or {}),
                            _watch_imported_dir(inbox),
                            batch_key,
                        )
                        logger.info("Monitor RRHH importo %s y movio %s archivo(s).", batch_key, len(moved))
                        _log_monitor_state(
                            f"importado:{batch_key}",
                            "Monitor RRHH: lote %s procesado correctamente. Archivos movidos: %s.",
                            batch_key,
                            len(moved),
                        )
                    except Exception as exc:
                        logger.exception("Monitor RRHH fallo al importar %s: %s", batch_key, exc)
                        if "No se detectaron archivos RRHH compatibles" in str(exc):
                            await asyncio.to_thread(
                                _write_rrhh_import_log,
                                _error_import_log_entries_for_paths(stable_files, batch_key, "rrhh_monitor", str(exc)),
                            )
                        error_dir = _watch_error_dir(inbox)
                        moved = await asyncio.to_thread(_move_files, stable_files, error_dir, batch_key)
                        report = await asyncio.to_thread(_write_import_error_report, error_dir, batch_key, exc, stable_files, moved)
                        logger.warning("Monitor RRHH movio %s archivo(s) a ERROR para %s.", len(moved), batch_key)
                        if report:
                            logger.warning("Monitor RRHH dejo reporte tecnico en %s.", report)
            await asyncio.wait_for(_rrhh_monitor_stop.wait(), timeout=interval)
        except asyncio.TimeoutError:
            continue
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Monitor RRHH continuo tras error: %s", exc)
            await asyncio.sleep(interval)
    logger.info("Monitor RRHH detenido.")


def start_rrhh_folder_monitor() -> None:
    global _rrhh_monitor_task, _rrhh_monitor_stop
    if not _env_bool("RRHH_WATCH_ENABLED", False):
        logger.info("Monitor RRHH deshabilitado.")
        return
    if _rrhh_monitor_task and not _rrhh_monitor_task.done():
        return
    _rrhh_monitor_stop = asyncio.Event()
    _rrhh_monitor_task = asyncio.create_task(_rrhh_monitor_loop())


async def stop_rrhh_folder_monitor() -> None:
    global _rrhh_monitor_task, _rrhh_monitor_stop
    if _rrhh_monitor_stop:
        _rrhh_monitor_stop.set()
    if _rrhh_monitor_task:
        _rrhh_monitor_task.cancel()
        with suppress(asyncio.CancelledError):
            await _rrhh_monitor_task
    _rrhh_monitor_task = None
    _rrhh_monitor_stop = None


def _rrhh_oracle_scheduler_enabled() -> bool:
    return _env_bool("RRHH_ORACLE_ACTIVITY_SYNC_ENABLED", False)


def _rrhh_oracle_scheduler_time() -> time:
    raw = os.getenv("RRHH_ORACLE_ACTIVITY_SYNC_TIME", "07:00").strip()
    try:
        hour, minute = raw.split(":", 1)
        return time(int(hour), int(minute))
    except Exception:
        logger.warning("RRHH Oracle actividad: hora invalida %r; se usa 07:00.", raw)
        return time(7, 0)


def _rrhh_oracle_fecha_vencida(now: datetime | None = None) -> str:
    now = now or datetime.now()
    return (now.date() - timedelta(days=1)).isoformat()


def _rrhh_oracle_backfill_enabled() -> bool:
    return _env_bool("RRHH_ORACLE_ACTIVITY_BACKFILL_ENABLED", True)


def _rrhh_oracle_backfill_max_days() -> int:
    return _env_int("RRHH_ORACLE_ACTIVITY_BACKFILL_MAX_DAYS", 15, minimum=1, maximum=120)


def _rrhh_oracle_max_days_per_run() -> int:
    return _env_int("RRHH_ORACLE_ACTIVITY_MAX_DAYS_PER_RUN", 1, minimum=1, maximum=15)


def _rrhh_oracle_retry_minutes() -> int:
    return _env_int("RRHH_ORACLE_ACTIVITY_RETRY_MINUTES", 15, minimum=5, maximum=240)


def _rrhh_oracle_last_imported_date_sync() -> str | None:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT MAX(date(substr(batch_key, 18, 4) || '-' || substr(batch_key, 22, 2) || '-' || substr(batch_key, 24, 2))) fecha
            FROM rrhh_import_batches
            WHERE batch_key GLOB 'oracle_actividad_[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]'
              AND status = 'complete'
            """
        )
        row = cur.fetchone()
        fecha = _to_date(row["fecha"] if row else None)
        if fecha:
            return fecha
        cur.execute(
            """
            SELECT MAX(fecha) fecha
            FROM rrhh_actividad_diaria
            WHERE origen_dato = 'oracle_auto'
            """
        )
        row = cur.fetchone()
        fecha = _to_date(row["fecha"] if row else None)
        if fecha:
            return fecha
        cur.execute(
            """
            SELECT MAX(fecha) fecha
            FROM rrhh_actividad_diaria
            WHERE TRIM(COALESCE(fecha, '')) <> ''
            """
        )
        row = cur.fetchone()
        return _to_date(row["fecha"] if row else None)
    finally:
        conn.close()


async def _rrhh_oracle_pending_dates(hasta_fecha: str) -> list[str]:
    hasta = datetime.strptime(hasta_fecha, "%Y-%m-%d").date()
    last_date_text = await asyncio.to_thread(_rrhh_oracle_last_imported_date_sync)
    if last_date_text:
        start = datetime.strptime(last_date_text, "%Y-%m-%d").date() + timedelta(days=1)
    else:
        start = hasta
    if start > hasta:
        return []
    all_dates = [
        (start + timedelta(days=offset)).isoformat()
        for offset in range((hasta - start).days + 1)
    ]
    if not _rrhh_oracle_backfill_enabled():
        return all_dates[-1:]
    return all_dates[-_rrhh_oracle_backfill_max_days():]


async def _rrhh_oracle_scheduler_loop() -> None:
    global _rrhh_oracle_scheduler_last_attempt, _rrhh_oracle_scheduler_retry_after
    assert _rrhh_oracle_scheduler_stop is not None
    logger.info(
        "Scheduler RRHH Oracle iniciado. Habilitado: %s. Hora diaria: %s. Dias por ciclo: %s. Reintento: %s min.",
        _rrhh_oracle_scheduler_enabled(),
        _rrhh_oracle_scheduler_time().strftime("%H:%M"),
        _rrhh_oracle_max_days_per_run(),
        _rrhh_oracle_retry_minutes(),
    )
    while not _rrhh_oracle_scheduler_stop.is_set():
        try:
            if _rrhh_oracle_scheduler_enabled():
                now = datetime.now()
                today = now.strftime("%Y-%m-%d")
                retry_ready = _rrhh_oracle_scheduler_retry_after is None or now >= _rrhh_oracle_scheduler_retry_after
                if now.time() >= _rrhh_oracle_scheduler_time() and retry_ready:
                    fecha_vencida = _rrhh_oracle_fecha_vencida(now)
                    pending_dates = await _rrhh_oracle_pending_dates(fecha_vencida)
                    if not pending_dates:
                        if _rrhh_oracle_scheduler_last_attempt != today:
                            logger.info("RRHH Oracle actividad: no hay fechas pendientes hasta %s.", fecha_vencida)
                            _rrhh_oracle_scheduler_last_attempt = today
                    else:
                        _rrhh_oracle_scheduler_last_attempt = today
                        _rrhh_oracle_scheduler_retry_after = None
                        for fecha_operativa in pending_dates[:_rrhh_oracle_max_days_per_run()]:
                            started = time_module.monotonic()
                            logger.info("RRHH Oracle actividad: iniciando fecha %s.", fecha_operativa)
                            try:
                                result = await _import_oracle_activity_locked(fecha_operativa, "rrhh_oracle_scheduler", True)
                            except Exception as exc:
                                _rrhh_oracle_scheduler_retry_after = datetime.now() + timedelta(minutes=_rrhh_oracle_retry_minutes())
                                logger.exception(
                                    "No se pudo importar RRHH actividad para %s. Reintento despues de %s min: %s",
                                    fecha_operativa,
                                    _rrhh_oracle_retry_minutes(),
                                    exc,
                                )
                                break
                            logger.info(
                                "RRHH Oracle actividad importada para %s: %s filas, %s actualizadas, %s sin Oracle. Duracion: %.1f s.",
                                fecha_operativa,
                                result.get("actividad"),
                                result.get("actividad_actualizada"),
                                result.get("actividad_sin_oracle"),
                                time_module.monotonic() - started,
                            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("No se pudo importar RRHH actividad desde Oracle: %s", exc)
        try:
            await asyncio.wait_for(_rrhh_oracle_scheduler_stop.wait(), timeout=300)
        except asyncio.TimeoutError:
            pass
    logger.info("Scheduler RRHH Oracle detenido.")


def start_rrhh_oracle_activity_scheduler() -> None:
    global _rrhh_oracle_scheduler_task, _rrhh_oracle_scheduler_stop
    if _rrhh_oracle_scheduler_task and not _rrhh_oracle_scheduler_task.done():
        return
    _rrhh_oracle_scheduler_stop = asyncio.Event()
    _rrhh_oracle_scheduler_task = asyncio.create_task(_rrhh_oracle_scheduler_loop())


async def stop_rrhh_oracle_activity_scheduler() -> None:
    global _rrhh_oracle_scheduler_task, _rrhh_oracle_scheduler_stop
    if _rrhh_oracle_scheduler_stop:
        _rrhh_oracle_scheduler_stop.set()
    if _rrhh_oracle_scheduler_task:
        _rrhh_oracle_scheduler_task.cancel()
        with suppress(asyncio.CancelledError):
            await _rrhh_oracle_scheduler_task
    _rrhh_oracle_scheduler_task = None
    _rrhh_oracle_scheduler_stop = None


async def _require_auth(request: Request) -> dict[str, Any]:
    auth = await current_auth(request)
    if not auth or auth.get("device_status") != "approved":
        raise HTTPException(status_code=401, detail="No autenticado.")
    await _attach_rrhh_scope(auth)
    if auth.get("rrhh_scope") == "sin_acceso":
        raise HTTPException(status_code=403, detail="El usuario no tiene acceso a Novedades CD.")
    return auth


async def _attach_rrhh_scope(auth: dict[str, Any]) -> None:
    if auth.get("role") == "admin":
        auth["rrhh_scope"] = "global"
        auth["rrhh_sectors"] = []
        return
    sectors: list[str] = []
    scope = "sin_acceso"
    async with auth_db(attach_operational=False) as db:
        async with db.execute(
            """
            SELECT scope, sector
            FROM auth_user_module_scopes
            WHERE username = ? AND module = ? AND active = 1
            ORDER BY scope
            """,
            (auth.get("username"), RRHH_SCOPE_MODULE),
        ) as cur:
            rows = [dict(row) for row in await cur.fetchall()]
    if any(row.get("scope") == "sin_acceso" for row in rows):
        scope = "sin_acceso"
    elif auth.get("role") in FULL_ACCESS_ROLES:
        scope = "global"
    elif any(row.get("scope") == "global" for row in rows):
        scope = "global"
    elif any(row.get("scope") == "sector_completo" for row in rows):
        scope = "sector_completo"
        for row in rows:
            sector = _norm(row.get("sector"))
            if row.get("scope") == "sector_completo" and sector and sector not in sectors:
                sectors.append(sector)
    auth["rrhh_scope"] = scope
    auth["rrhh_sectors"] = sectors


def _can_see_all(auth: dict[str, Any]) -> bool:
    return auth.get("role") in FULL_ACCESS_ROLES or auth.get("rrhh_scope") == "global"


def _can_see_gerencia(auth: dict[str, Any]) -> bool:
    return _can_see_all(auth) or auth.get("rrhh_scope") == "sector_completo"


def _require_import_role(auth: dict[str, Any]) -> None:
    if auth.get("role") not in IMPORT_ROLES:
        raise HTTPException(status_code=403, detail="Requiere perfil admin o RRHH.")


def _require_rrhh_write_role(auth: dict[str, Any]) -> None:
    if auth.get("role") not in FULL_ACCESS_ROLES:
        raise HTTPException(status_code=403, detail="Requiere perfil admin o RRHH.")


async def _latest_batch_id() -> int | None:
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute(
            """
            SELECT b.batch_id
            FROM rrhh_import_batches b
            LEFT JOIN rrhh_actividad_diaria a ON a.batch_id = b.batch_id
            WHERE b.status = 'complete'
            GROUP BY b.batch_id
            ORDER BY CASE WHEN MAX(a.fecha) IS NULL THEN 1 ELSE 0 END,
                     MAX(a.fecha) DESC,
                     b.imported_at DESC,
                     b.batch_id DESC
            LIMIT 1
            """
        ) as cur:
            row = await cur.fetchone()
    return int(row[0]) if row else None


async def _resolve_batch_id(batch_id: int | None) -> int:
    if batch_id:
        return batch_id
    latest = await _latest_batch_id()
    if not latest:
        raise HTTPException(status_code=404, detail="Todavia no hay lotes RRHH importados.")
    return latest


def _sql_literals(values: list[str]) -> str:
    return ", ".join("'" + value.replace("'", "''") + "'" for value in values)


def _visibility_sql(auth: dict[str, Any], alias: str = "", sector_expression: str | None = None) -> str:
    if _can_see_all(auth):
        return "1=1"
    if auth.get("rrhh_scope") == "sector_completo":
        sectors = [_norm(sector) for sector in auth.get("rrhh_sectors", []) if _norm(sector)]
        if not sectors or not sector_expression:
            return "0=1"
        return f"{sector_expression} IN ({_sql_literals(sectors)})"
    prefix = f"{alias}." if alias else ""
    return f"COALESCE({prefix}es_gerencia, 0) = 0"


def _append_persona_filter(
    where: list[str],
    params: list[Any],
    search: str,
    *,
    record_alias: str,
    legajero_alias: str = "l",
    name_columns: tuple[str, ...],
) -> None:
    text = _norm(search)
    if not text:
        return
    numeric = _norm_legajo(text)
    like = f"%{text.upper()}%"
    clauses = [
        f"{record_alias}.legajo = ?",
        f"LTRIM({record_alias}.legajo, '0') = ?",
        f"UPPER(COALESCE({legajero_alias}.nombre, '')) LIKE ?",
    ]
    params.extend([numeric, numeric, like])
    for column in name_columns:
        clauses.append(f"UPPER(COALESCE({column}, '')) LIKE ?")
        params.append(like)
    where.append(f"({' OR '.join(clauses)})")


def _multi_query_values(request: Request, key: str, fallback: str = "ALL") -> list[str]:
    values = request.query_params.getlist(key) or ([fallback] if fallback else [])
    out: list[str] = []
    for value in values:
        for part in str(value).split("|"):
            item = _norm(part)
            if item and item != "ALL" and item not in out:
                out.append(item)
    return out


def _append_multi_filter(where: list[str], params: list[Any], expression: str, values: list[str]) -> None:
    if not values:
        return
    placeholders = ", ".join("?" for _ in values)
    where.append(f"{expression} IN ({placeholders})")
    params.extend(values)


def _productive_db_local_only_enabled() -> bool:
    return os.getenv("PRODUCTIVE_DB_LOCAL_ONLY", "0").strip().lower() in {"1", "true", "yes", "si"}


def _ensure_rrhh_java_helper_compiled() -> None:
    javac_bin = os.getenv(
        "PRODUCTIVE_DB_JAVAC_BIN",
        r"C:\Program Files\Android\openjdk\jdk-21.0.8\bin\javac.exe",
    ).strip()
    if not Path(javac_bin).exists():
        raise RuntimeError(f"No se encontro javac para el fallback JDBC: {javac_bin}")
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


def _query_rrhh_presencias_jdbc(fecha: str, legajos: list[str]) -> list[dict[str, Any]]:
    if _productive_db_local_only_enabled():
        raise RuntimeError("La BD productiva Oracle esta temporalmente bloqueada por configuracion.")
    clean_legajos = [_norm_legajo(item) for item in legajos if _norm_legajo(item)]
    if not clean_legajos:
        return []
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
    if not all([user, password, host, service_name]):
        raise RuntimeError("Faltan variables JDBC PRODUCTIVE_DB_USER, PRODUCTIVE_DB_PASSWORD, PRODUCTIVE_DB_HOST o PRODUCTIVE_DB_SERVICE_NAME.")
    if not Path(java_bin).exists():
        raise RuntimeError(f"No se encontro Java para fallback JDBC: {java_bin}")
    if not Path(ojdbc_jar).exists():
        raise RuntimeError(f"No se encontro el driver JDBC Oracle: {ojdbc_jar}")
    _ensure_rrhh_java_helper_compiled()
    jdbc_url = f"jdbc:oracle:thin:@//{host}:{port}/{service_name}"
    classpath = os.pathsep.join([str(JAVA_BUILD_DIR), ojdbc_jar])
    # La columna FECHA de T_VTADOT_ZHR_PRESENCIAS se almacena como YYYYMMDD
    # (por ejemplo 20261116), aunque el resto del backend trabaja en ISO.
    fecha_oracle = re.sub(r"[^0-9]", "", str(fecha))
    if len(fecha_oracle) == 8 and "-" in str(fecha):
        fecha_oracle = str(fecha).replace("-", "")
    command = [
        java_bin,
        "-cp",
        classpath,
        "OracleProductividadQuery",
        jdbc_url,
        user,
        password,
        fecha_oracle,
        fecha_oracle,
        "rrhh_presencias",
        ",".join(clean_legajos),
    ]
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
        timeout=int(os.getenv("PRODUCTIVE_DB_JDBC_TIMEOUT_SECONDS", "300")),
    )
    if result.returncode != 0:
        raise RuntimeError(f"No se pudo consultar Oracle via JDBC. STDERR: {result.stderr.strip() or result.stdout.strip()}")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"La respuesta JDBC no fue JSON valido. Salida: {result.stdout[:300]}") from exc


def _oracle_time_text(*values: Any) -> str | None:
    for value in values:
        if isinstance(value, datetime):
            return value.strftime("%H:%M:%S")
        if isinstance(value, time):
            return value.strftime("%H:%M:%S")
        if isinstance(value, (int, float)) and 0 <= float(value) < 24:
            total_minutes = round(float(value) * 60)
            return f"{total_minutes // 60:02d}:{total_minutes % 60:02d}:00"
        text = _norm(value)
        if not text:
            continue
        compact_datetime = re.search(r"(?:^|\s)(\d{8})\s+(\d{6})(?:$|\s)", text)
        if compact_datetime:
            text = compact_datetime.group(2)
        if re.fullmatch(r"\d+(?:[.,]\d+)?", text):
            numeric = float(text.replace(',', '.'))
            if 0 <= numeric < 24:
                total_minutes = round(numeric * 60)
                return f"{total_minutes // 60:02d}:{total_minutes % 60:02d}:00"
        match = re.search(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", text)
        if not match:
            match = re.search(r"\b(\d{1,2})[.](\d{2})(?:[.](\d{2}))?\b", text)
        if not match and re.fullmatch(r"\d{3,4}", text):
            padded = text.zfill(4)
            match = re.match(r"(\d{2})(\d{2})", padded)
        if not match and re.fullmatch(r"\d{6}", text):
            match = re.match(r"(\d{2})(\d{2})(\d{2})", text)
        if match:
            seconds = match.group(3) if len(match.groups()) >= 3 else "0"
            return f"{int(match.group(1)):02d}:{int(match.group(2)):02d}:{int(seconds or 0):02d}"
    return None


def _oracle_activity_schedule(row: dict[str, Any]) -> dict[str, Any]:
    descripcion = _norm(row.get("PLAN_HORARIO"))
    start = _oracle_theoretical_start(row)
    end = _oracle_time_text(row.get("FECHA_FIN"), row.get("SALIDAT"))
    hours = _to_hours(row.get("HORAS_TEORICAS"))
    if descripcion:
        return {
            "descripcion": descripcion,
            "inicio": (start or "")[:5],
            "fin": (end or "")[:5],
            "horas": hours,
        }
    if start and hours > 0:
        parsed = _parse_schedule(f"{hours:g} hs {start[:5]}")
        if end:
            parsed["fin"] = end[:5]
        return parsed
    return {"descripcion": "", "inicio": (start or "")[:5], "fin": (end or "")[:5], "horas": hours}


def _oracle_theoretical_start(row: dict[str, Any]) -> str | None:
    """Normaliza el inicio teórico; Oracle lo expone con nombres distintos según la vista."""
    for key in ("HORA_INICIO", "ENTRADAT", "INGRESO_TEORICO", "HORA_ENTRADA_TEORICA", "HORARIO_TEORICO", "HORA_TEORICA"):
        value = _oracle_time_text(row.get(key))
        if value:
            return value
    # PLAN_HORARIO es un código (por ejemplo 9130/8140), no una hora.
    # Nunca debe interpretarse como HHMM.
    return None


def _latest_legajero_rows_for_oracle(cur: sqlite3.Cursor) -> list[dict[str, Any]]:
    cur.execute(
        """
        SELECT *
        FROM (
            SELECT l.*,
                   ROW_NUMBER() OVER (
                       PARTITION BY l.legajo
                       ORDER BY b.imported_at DESC, l.batch_id DESC, l.id DESC
                   ) rn
            FROM rrhh_legajero l
            JOIN rrhh_import_batches b ON b.batch_id = l.batch_id
            WHERE b.status = 'complete'
              AND TRIM(COALESCE(l.fecha_baja, '')) = ''
              AND TRIM(COALESCE(l.legajo, '')) <> ''
        )
        WHERE rn = 1
        ORDER BY legajo
        """
    )
    return [dict(row) for row in cur.fetchall()]


def _oracle_activity_payload(
    batch_id: int,
    fecha_operativa: str,
    legajero_rows: list[dict[str, Any]],
    oracle_rows: list[dict[str, Any]],
    codes: dict[str, dict[str, str]],
    no_count_patterns: list[str],
) -> tuple[list[tuple[Any, ...]], int]:
    window_start = datetime.strptime(f"{fecha_operativa} 14:00:00", "%Y-%m-%d %H:%M:%S")
    window_end = window_start + timedelta(days=1) - timedelta(seconds=1)
    oracle_by_legajo: dict[str, list[dict[str, Any]]] = {}
    for row in oracle_rows:
        legajo = _norm_legajo(row.get("LEGAJO_NORM"))
        if legajo:
            oracle_by_legajo.setdefault(legajo, []).append(row)
    payload: list[tuple[Any, ...]] = []
    matched = 0
    source_key = f"oracle:{fecha_operativa}"
    for leg_row in legajero_rows:
        legajo = _norm_legajo(leg_row.get("legajo"))
        oracle_row = _select_oracle_presence_row(
            oracle_by_legajo.get(legajo, []),
            fecha_iso=fecha_operativa,
            window_start=window_start,
            window_end=window_end,
        )
        if not oracle_row:
            continue
        matched += 1
        aus_codigo = _norm(oracle_row.get("CLASE_AUSENTISMO"))
        motivo = _norm(oracle_row.get("DESCRIPCION_AUS"))
        schedule = _oracle_activity_schedule(oracle_row)
        aus_info = _classify_ausentismo(aus_codigo, motivo, schedule.get("descripcion"), codes, no_count_patterns)
        entrada = _oracle_time_text(oracle_row.get("ENTRADA_REAL"), oracle_row.get("ENTRADAR"))
        salida = _oracle_time_text(oracle_row.get("SALIDA_REAL"), oracle_row.get("SALIDAR"))
        raw = json.dumps(oracle_row, ensure_ascii=False, default=str)
        payload.append((
            batch_id,
            legajo,
            _norm(oracle_row.get("NOMBRE_ORACLE")) or _norm(leg_row.get("nombre")),
            fecha_operativa,
            _norm(leg_row.get("division_personal")),
            _norm(leg_row.get("sucursal")),
            _norm(leg_row.get("desc_sector_generico")) or _norm(oracle_row.get("DESC_UNORG")),
            _norm(leg_row.get("desc_grupo_personal")),
            _norm(leg_row.get("desc_area_personal")),
            "",
            _norm(oracle_row.get("PLAN_PAUSAS")),
            _norm(oracle_row.get("PLAN_HORARIO")),
            schedule["descripcion"],
            schedule["inicio"],
            schedule["fin"],
            _to_hours(schedule["horas"]),
            aus_codigo,
            aus_info["codigo_norm"],
            aus_info["tratamiento"],
            aus_info["tipo"],
            aus_info["clasificacion"],
            aus_info["contabiliza"],
            aus_info["regla"],
            motivo,
            "",
            entrada,
            None,
            None,
            "",
            salida,
            _to_hours(oracle_row.get("HS_TRABAJADAS")),
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            0.0,
            _to_hours(oracle_row.get("TARDANZAS")),
            0.0,
            int(leg_row.get("es_gerencia") or 0),
            "oracle_auto",
            "T_VTADOT_ZHR_PRESENCIAS",
            source_key,
            None,
            raw,
        ))
    return payload, matched


def _import_oracle_activity_sync(fecha_operativa: str, imported_by: str = "rrhh_oracle_scheduler", force: bool = True) -> dict[str, Any]:
    fecha_operativa = _to_date(fecha_operativa) or fecha_operativa
    batch_key = f"oracle_actividad_{fecha_operativa.replace('-', '')}"
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    cur = conn.cursor()
    try:
        legajero_rows = _latest_legajero_rows_for_oracle(cur)
        if not legajero_rows:
            raise RuntimeError("No hay legajero activo para consultar actividad Oracle.")
        cur.execute("SELECT batch_id FROM rrhh_import_batches WHERE batch_key = ?", (batch_key,))
        existing = cur.fetchone()
        if existing and not force:
            raise RuntimeError(f"El lote {batch_key} ya existe. Usar force=true para reimportar.")
        # Oracle se consulta antes de modificar el lote vigente. Si la conexion
        # falla o vence el tiempo, la actividad previa queda disponible.
        legajos = [_norm_legajo(row.get("legajo")) for row in legajero_rows if _norm_legajo(row.get("legajo"))]
        oracle_rows: list[dict[str, Any]] = []
        oracle_dates = [
            fecha_operativa,
            (datetime.strptime(fecha_operativa, "%Y-%m-%d").date() + timedelta(days=1)).isoformat(),
        ]
        for oracle_date in oracle_dates:
            for start in range(0, len(legajos), 850):
                chunk = legajos[start:start + 850]
                logger.info(
                    "RRHH Oracle actividad: consultando fecha Oracle %s, legajos %s-%s de %s.",
                    oracle_date,
                    start + 1,
                    start + len(chunk),
                    len(legajos),
                )
                query_started = time_module.monotonic()
                rows = _query_rrhh_presencias_jdbc(oracle_date, chunk)
                oracle_rows.extend(rows)
                logger.info(
                    "RRHH Oracle actividad: consulta %s completada, %s filas en %.1f s.",
                    oracle_date,
                    len(rows),
                    time_module.monotonic() - query_started,
                )
        logger.info(
            "RRHH Oracle actividad: consultas finalizadas para %s (%s filas Oracle). Preparando reemplazo atomico.",
            fecha_operativa,
            len(oracle_rows),
        )
        if existing:
            existing_batch_id = int(existing["batch_id"])
        logger.info("RRHH Oracle actividad: aplicando lote %s en SQLite.", batch_key)
        if existing:
            _delete_rrhh_batch_children(cur, existing_batch_id)
            cur.execute("DELETE FROM rrhh_import_batches WHERE batch_id = ?", (existing_batch_id,))
        cur.execute(
            """
            INSERT INTO rrhh_import_batches (batch_key, source_dir, imported_by, status, files_json)
            VALUES (?, ?, ?, 'running', ?)
            """,
            (
                batch_key,
                "ORACLE:T_VTADOT_ZHR_PRESENCIAS",
                imported_by,
                json.dumps({"oracle_table": "T_VTADOT_ZHR_PRESENCIAS", "fecha_operativa": fecha_operativa}, ensure_ascii=False),
            ),
        )
        batch_id = int(cur.lastrowid)
        codes, no_count_patterns = _load_ausentismo_classifier(cur, batch_id)
        logger.info("RRHH Oracle actividad: clasificadores cargados para %s.", fecha_operativa)
        payload, matched = _oracle_activity_payload(batch_id, fecha_operativa, legajero_rows, oracle_rows, codes, no_count_patterns)
        logger.info(
            "RRHH Oracle actividad: payload preparado para %s (%s filas; %s legajos coincidentes). Guardando.",
            fecha_operativa,
            len(payload),
            matched,
        )
        stats = _insert_actividad_payload(cur, payload, source="oracle_auto")
        summary = {
            "modo_importacion": "oracle_auto",
            "fecha_operativa": fecha_operativa,
            "legajero_activo": len(legajero_rows),
            "oracle_rows": len(oracle_rows),
            "oracle_legajos_match": matched,
            "actividad": stats["inserted"],
            "actividad_actualizada": stats["updated"],
            "actividad_sin_oracle": len(legajero_rows) - matched,
        }
        cur.execute(
            """
            UPDATE rrhh_import_batches
            SET status = 'complete', summary_json = ?, error = NULL
            WHERE batch_id = ?
            """,
            (json.dumps(summary, ensure_ascii=False), batch_id),
        )
        conn.commit()
        logger.info("RRHH Oracle actividad: lote %s confirmado en SQLite.", batch_key)
        _write_rrhh_import_log([
            _import_log_entry(
                batch_key,
                imported_by,
                "oracle_auto",
                "actividad",
                Path("T_VTADOT_ZHR_PRESENCIAS"),
                len(oracle_rows),
                stats["inserted"],
                "OK",
                f"fecha_operativa={fecha_operativa}; actualizadas={stats['updated']}; sin_oracle={summary['actividad_sin_oracle']}",
            )
        ])
        return {"batch_id": batch_id, "batch_key": batch_key, **summary}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _parse_oracle_presence_datetime(value: Any, fecha_iso: str) -> datetime | None:
    text = _norm(value)
    if not text:
        return None
    candidates = [text]
    digits = re.sub(r"\D", "", text)
    if len(digits) >= 12:
        candidates.append(f"{digits[:8]} {digits[8:10]}:{digits[10:12]}")
    if re.fullmatch(r"\d{1,2}:\d{2}", text):
        candidates.append(f"{fecha_iso} {text}")
    formats = ("%Y%m%d %H:%M:%S", "%Y%m%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M", "%Y-%m-%d")
    for candidate in candidates:
        for fmt in formats:
            with suppress(ValueError):
                return datetime.strptime(candidate, fmt)
    return None


def _presence_hours(value: Any) -> float:
    try:
        return float(_norm(value).replace(",", ".") or 0)
    except ValueError:
        return 0.0


def _presence_entry_exit(oracle_row: dict[str, Any], fecha_iso: str) -> tuple[datetime | None, datetime | None]:
    entrada = _parse_oracle_presence_datetime(oracle_row.get("ENTRADAR"), fecha_iso)
    salida = _parse_oracle_presence_datetime(oracle_row.get("SALIDAR"), fecha_iso)
    if not entrada:
        entrada = _parse_oracle_presence_datetime(oracle_row.get("ENTRADA_REAL"), fecha_iso)
    if not salida:
        salida = _parse_oracle_presence_datetime(oracle_row.get("SALIDA_REAL"), fecha_iso)
    if entrada and salida and salida < entrada:
        salida = salida + timedelta(days=1)
    return entrada, salida


def _presence_display_hours(
    oracle_row: dict[str, Any] | None,
    fecha_iso: str,
    *,
    window_start: datetime,
    window_end: datetime,
) -> str:
    if not oracle_row:
        return ""
    raw_hours = _presence_hours(oracle_row.get("HS_TRABAJADAS"))
    if raw_hours > 0:
        return f"{raw_hours:.2f}"
    if oracle_row.get("_FICHADA_IGNORADA_JORNADA") or oracle_row.get("_FICHADA_FUERA_JORNADA"):
        return f"{raw_hours:.2f}" if _norm(oracle_row.get("HS_TRABAJADAS")) else ""
    entrada, salida = _presence_entry_exit(oracle_row, fecha_iso)
    if entrada and salida:
        if salida > entrada:
            hours = (salida - entrada).total_seconds() / 3600
            return f"{hours:.2f}"
    return f"{raw_hours:.2f}" if _norm(oracle_row.get("HS_TRABAJADAS")) else ""


def _presence_reason_kind(value: Any) -> str:
    text = _norm(value).upper()
    if not text:
        return ""
    if "VACAC" in text or "VACACIONES" in text:
        return "vacaciones"
    if "HOME OFFICE" in text or "HOMEOFFICE" in text:
        return "home_office"
    if (
        "FRANCO" in text
        or "DESCANSO JORNADA NOCTURNA" in text
        or "DESCANSO EN HORA NOCT" in text
        or "DESCANSO HORA NOCT" in text
        or "DESCANSO NOCT" in text
    ):
        return "franco"
    return "ausente"


def _presence_status(
    oracle_row: dict[str, Any] | None,
    fecha_iso: str,
    now_dt: datetime,
    *,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
) -> dict[str, Any]:
    if not oracle_row:
        return {"estado": "sin_registro", "estado_label": "Sin registro", "disponible": False}
    ausencia = _norm(oracle_row.get("DESCRIPCION_AUS"))
    reason_kind = _presence_reason_kind(ausencia)
    if oracle_row.get("_FICHADA_IGNORADA_JORNADA") or oracle_row.get("_FICHADA_FUERA_JORNADA"):
        return {"estado": "sin_fichada", "estado_label": "Sin fichada", "disponible": False}
    entrada, salida = _presence_entry_exit(oracle_row, fecha_iso)
    hs_trabajadas = _presence_hours(oracle_row.get("HS_TRABAJADAS"))
    # ENTRADAR/SALIDAR son las fichadas crudas; ENTRADA_REAL/SALIDA_REAL
    # pueden venir vacías en jornadas todavía abiertas.
    has_presence = bool(
        _norm(oracle_row.get("ENTRADA_REAL"))
        or _norm(oracle_row.get("SALIDA_REAL"))
        or _norm(oracle_row.get("ENTRADAR"))
        or _norm(oracle_row.get("SALIDAR"))
        or entrada
        or salida
        or hs_trabajadas > 0
    )
    if reason_kind in {"vacaciones", "franco", "home_office"} and not has_presence:
        labels = {"vacaciones": "Vacaciones", "franco": "Franco", "home_office": "Home Office"}
        return {"estado": reason_kind, "estado_label": labels[reason_kind], "disponible": False}
    if reason_kind == "ausente" and not has_presence:
        return {"estado": "ausente", "estado_label": "Ausente", "disponible": False}
    if not has_presence:
        return {"estado": "sin_fichada", "estado_label": "Sin fichada", "disponible": False}
    disponible = False
    if entrada and not salida:
        disponible = entrada <= now_dt and (window_end is None or now_dt <= window_end)
    elif entrada and salida:
        disponible = entrada <= now_dt <= salida
    elif salida:
        disponible = (window_start is None or window_start <= now_dt) and now_dt <= salida
    estado = "disponible" if disponible else "presente_no_disponible"
    label = "Disponible ahora" if disponible else "Presente hoy"
    return {"estado": estado, "estado_label": label, "disponible": disponible}


def _fold_config_key(value: Any) -> str:
    text = unicodedata.normalize("NFKD", _norm(value))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"\s+", " ", text).strip().upper()
    return text


def _parse_hhmm(value: Any, fallback: time) -> time:
    text = _norm(value)
    try:
        hour, minute = text.split(":", 1)
        return time(int(hour), int(minute[:2]))
    except Exception:
        return fallback


def _rrhh_logistic_windows_path() -> Path:
    return _env_path("RRHH_LOGISTIC_WINDOWS_PATH", DEFAULT_RRHH_LOGISTIC_WINDOWS_PATH) or DEFAULT_RRHH_LOGISTIC_WINDOWS_PATH


def _rrhh_logistic_windows_config() -> dict[str, dict[str, Any]]:
    default_config = {
        "default": {"inicio": "14:00", "fin": "13:59", "descripcion": "Jornada logistica general"},
        "CD-TRAFICO": {"inicio": "14:00", "fin": "13:59", "lunes_inicio": "14:00", "margen_ingreso_minutos": 30, "descripcion": "Jornada logistica Trafico"},
    }
    path = _rrhh_logistic_windows_path()
    try:
        if path.exists():
            with path.open("r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                return {
                    _fold_config_key(key) if key != "default" else "default": value
                    for key, value in loaded.items()
                    if isinstance(value, dict)
                } | {"default": loaded.get("default", default_config["default"])}
    except Exception as exc:
        logger.warning("No se pudo leer configuracion de jornadas RRHH %s: %s", path, exc)
    return default_config


def _rrhh_operational_window(now_dt: datetime | None = None, sectores: list[str] | None = None) -> dict[str, Any]:
    now_dt = now_dt or datetime.now()
    config = _rrhh_logistic_windows_config()
    default_window = config.get("default") or {"inicio": "14:00", "fin": "13:59", "descripcion": "Jornada logistica general"}
    sector_keys = sorted({_fold_config_key(sector) for sector in (sectores or []) if _norm(sector)})
    matched_windows: dict[str, dict[str, Any]] = {
        key: config[key]
        for key in sector_keys
        if key in config
    }
    unique_profiles = {
        json.dumps(
            {
                "inicio": value.get("inicio"),
                "fin": value.get("fin"),
                "lunes_inicio": value.get("lunes_inicio"),
                "margen_ingreso_minutos": value.get("margen_ingreso_minutos"),
            },
            sort_keys=True,
        )
        for value in matched_windows.values()
    }
    if len(matched_windows) == 1 and len(sector_keys) == 1:
        jornada_key = next(iter(matched_windows))
        selected = matched_windows[jornada_key]
        source = "sector"
        mixed = False
    elif matched_windows and len(unique_profiles) == 1 and len(matched_windows) == len(sector_keys):
        jornada_key = "+".join(matched_windows)
        selected = next(iter(matched_windows.values()))
        source = "sectores"
        mixed = False
    else:
        jornada_key = "default"
        selected = default_window
        source = "default" if not matched_windows else "default_por_mezcla"
        mixed = bool(matched_windows and len(sector_keys) > 1)
    start_clock = _parse_hhmm(selected.get("inicio"), time(6, 0))
    end_clock = _parse_hhmm(selected.get("fin"), time(5, 59))
    entry_margin_minutes = _env_int("RRHH_LOGISTIC_DEFAULT_ENTRY_MARGIN_MINUTES", int(selected.get("margen_ingreso_minutos") or 0), minimum=0, maximum=240)
    start_day = now_dt.date()
    end_day = now_dt.date() + timedelta(days=1)
    start_for_window = start_clock
    if now_dt.time() < start_clock:
        start_day = start_day - timedelta(days=1)
        end_day = now_dt.date()
        if now_dt.weekday() == 0 and selected.get("lunes_inicio"):
            start_for_window = _parse_hhmm(selected.get("lunes_inicio"), start_clock)
    start_dt = datetime.combine(start_day, start_for_window)
    end_dt = datetime.combine(end_day, end_clock)
    if end_dt <= start_dt:
        end_dt = start_dt + timedelta(days=1) - timedelta(seconds=1)
    return {
        "fecha": start_day.isoformat(),
        "inicio": start_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "fin": end_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "now": now_dt,
        "jornada_key": jornada_key,
        "jornada_descripcion": _norm(selected.get("descripcion")) or jornada_key,
        "jornada_inicio_hora": start_for_window.strftime("%H:%M"),
        "jornada_fin_hora": end_clock.strftime("%H:%M"),
        "jornada_margen_ingreso_minutos": entry_margin_minutes,
        "jornada_source": source,
        "jornada_mixta": mixed,
        "jornada_sectores": sector_keys,
    }


def _select_oracle_presence_row(
    rows: list[dict[str, Any]],
    *,
    fecha_iso: str,
    window_start: datetime,
    window_end: datetime,
    entry_cutoff: datetime | None = None,
) -> dict[str, Any] | None:
    if not rows:
        return None

    def row_datetimes(row: dict[str, Any]) -> tuple[str, datetime | None, datetime | None]:
        raw_fecha = _norm(row.get("FECHA"))
        row_fecha = f"{raw_fecha[:4]}-{raw_fecha[4:6]}-{raw_fecha[6:8]}" if re.fullmatch(r"\d{8}", raw_fecha) else fecha_iso
        entrada = _parse_oracle_presence_datetime(row.get("ENTRADAR"), row_fecha)
        salida = _parse_oracle_presence_datetime(row.get("SALIDAR"), row_fecha)
        if not entrada:
            entrada = _parse_oracle_presence_datetime(row.get("ENTRADA_REAL"), row_fecha)
        if not salida:
            salida = _parse_oracle_presence_datetime(row.get("SALIDA_REAL"), row_fecha)
        return row_fecha, entrada, salida

    def is_ignored_carryover(row: dict[str, Any]) -> bool:
        if entry_cutoff is None:
            return False
        _row_fecha, entrada, salida = row_datetimes(row)
        return bool(entrada and salida and entrada < entry_cutoff and salida > window_start)

    def timed_presence_overlaps(entrada: datetime | None, salida: datetime | None) -> bool:
        if entrada:
            interval_end = salida or window_end
            return entrada <= window_end and interval_end >= window_start
        if salida:
            return window_start <= salida <= window_end
        return False

    def is_outside_window(row: dict[str, Any]) -> bool:
        _row_fecha, entrada, salida = row_datetimes(row)
        if not (entrada or salida):
            return False
        return not timed_presence_overlaps(entrada, salida)

    def row_score(row: dict[str, Any]) -> tuple[int, str]:
        raw_fecha = _norm(row.get("FECHA"))
        row_fecha, entrada, salida = row_datetimes(row)
        ausencia = _norm(row.get("DESCRIPCION_AUS"))
        hs = _presence_hours(row.get("HS_TRABAJADAS"))
        has_presence = bool(_norm(row.get("ENTRADA_REAL")) or _norm(row.get("SALIDA_REAL")) or hs > 0)
        ignored = is_ignored_carryover(row)
        overlaps = timed_presence_overlaps(entrada, salida)
        if overlaps and not ignored:
            return (100, raw_fecha)
        if ausencia and window_start.date().isoformat() <= row_fecha <= window_end.date().isoformat():
            return (80, raw_fecha)
        if has_presence and not ignored and not (entrada or salida):
            return (70, raw_fecha)
        if row_fecha == fecha_iso:
            return (50, raw_fecha)
        if ausencia:
            return (30, raw_fecha)
        return (10, raw_fecha)

    selected = max(rows, key=row_score)
    if is_ignored_carryover(selected):
        selected = dict(selected)
        selected["_FICHADA_IGNORADA_JORNADA"] = True
    elif is_outside_window(selected):
        selected = dict(selected)
        selected["_FICHADA_FUERA_JORNADA"] = True
    return selected


def _dates_between(start_dt: datetime, end_dt: datetime) -> list[str]:
    current = start_dt.date()
    end_date = end_dt.date()
    out: list[str] = []
    while current <= end_date:
        out.append(current.isoformat())
        current += timedelta(days=1)
    return out


def _rollup_presencias(rows: list[dict[str, Any]], group_key: str, label_key: str = "label") -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    for row in rows:
        label = _norm(row.get(group_key)) or "Sin dato"
        item = grouped.setdefault(
            label,
            {
                label_key: label,
                "dotacion": 0,
                "presentes_hoy": 0,
                "disponibles": 0,
                "presentes_no_disponibles": 0,
                "ausentes": 0,
                "vacaciones": 0,
                "francos": 0,
                "home_office": 0,
                "sin_registro": 0,
                "sin_fichada": 0,
            },
        )
        item["dotacion"] += 1
        estado = row.get("estado")
        if estado in {"disponible", "presente_no_disponible"}:
            item["presentes_hoy"] += 1
        if estado == "disponible":
            item["disponibles"] += 1
        elif estado == "presente_no_disponible":
            item["presentes_no_disponibles"] += 1
        elif estado == "ausente":
            item["ausentes"] += 1
        elif estado == "vacaciones":
            item["vacaciones"] += 1
        elif estado == "franco":
            item["francos"] += 1
        elif estado == "home_office":
            item["home_office"] += 1
        elif estado == "sin_registro":
            item["sin_registro"] += 1
        elif estado == "sin_fichada":
            item["sin_fichada"] += 1
    return sorted(grouped.values(), key=lambda item: (-item["dotacion"], item[label_key]))


CONSOLIDATED_CTES = """
latest_legajero AS (
    SELECT *
    FROM (
        SELECT l.*,
               ROW_NUMBER() OVER (
                   PARTITION BY l.legajo
                   ORDER BY b.imported_at DESC, l.batch_id DESC, l.id DESC
               ) rn
        FROM rrhh_legajero l
        JOIN rrhh_import_batches b ON b.batch_id = l.batch_id
        WHERE b.status = 'complete'
    )
    WHERE rn = 1
),
actividad_consolidada AS (
    SELECT *
    FROM (
        SELECT a.*,
               ROW_NUMBER() OVER (
                   PARTITION BY a.legajo, a.fecha
                   ORDER BY b.imported_at DESC, a.batch_id DESC, a.id DESC
               ) rn
        FROM rrhh_actividad_diaria a
        JOIN rrhh_import_batches b ON b.batch_id = a.batch_id
        WHERE b.status = 'complete'
    )
    WHERE rn = 1
),
sanciones_consolidadas AS (
    SELECT *
    FROM (
        SELECT s.*,
               ROW_NUMBER() OVER (
                   PARTITION BY s.legajo, COALESCE(s.inicio,''), COALESCE(s.fin,''), COALESCE(s.cod,''), COALESCE(s.creacion,''), COALESCE(s.descripcion,''), COALESCE(s.causa_sancion,''), COALESCE(s.descripcion_causa,'')
                   ORDER BY b.imported_at DESC, s.batch_id DESC, s.id DESC
               ) rn
        FROM rrhh_sanciones s
        JOIN rrhh_import_batches b ON b.batch_id = s.batch_id
        WHERE b.status = 'complete'
    )
    WHERE rn = 1
),
fichadas_consolidadas AS (
    SELECT *
    FROM (
        SELECT f.*,
               ROW_NUMBER() OVER (
                   PARTITION BY f.legajo, f.fecha_fichada, COALESCE(f.sentido,''), COALESCE(f.ubicacion,''), COALESCE(f.tipo_lectura,'')
                   ORDER BY b.imported_at DESC, f.batch_id DESC, f.id DESC
               ) rn
        FROM rrhh_fichadas f
        JOIN rrhh_import_batches b ON b.batch_id = f.batch_id
        WHERE b.status = 'complete'
    )
    WHERE rn = 1
)
"""


def _with_consolidated(extra_ctes: str = "") -> str:
    return f"WITH {extra_ctes}" if extra_ctes.strip() else ""


async def _ensure_consolidated_temp(
    db: aiosqlite.Connection,
    *,
    actividad: bool = True,
    sanciones: bool = True,
    fichadas: bool = True,
) -> None:
    await db.executescript(
        """
        DROP TABLE IF EXISTS temp.latest_legajero;
        DROP TABLE IF EXISTS temp.actividad_consolidada;
        DROP TABLE IF EXISTS temp.sanciones_consolidadas;
        DROP TABLE IF EXISTS temp.fichadas_consolidadas;

        CREATE TEMP TABLE latest_legajero AS
        SELECT *
        FROM (
            SELECT l.*,
                   ROW_NUMBER() OVER (
                       PARTITION BY l.legajo
                       ORDER BY b.imported_at DESC, l.batch_id DESC, l.id DESC
                   ) rn
            FROM rrhh_legajero l
            JOIN rrhh_import_batches b ON b.batch_id = l.batch_id
            WHERE b.status = 'complete'
        )
        WHERE rn = 1;
        CREATE INDEX temp.idx_tmp_latest_legajero ON latest_legajero(legajo);
        """
    )
    if actividad:
        await db.executescript(
            """
        CREATE TEMP TABLE actividad_consolidada AS
        SELECT *
        FROM (
            SELECT a.*,
                   ROW_NUMBER() OVER (
                       PARTITION BY a.legajo, a.fecha
                       ORDER BY b.imported_at DESC, a.batch_id DESC, a.id DESC
                   ) rn
            FROM rrhh_actividad_diaria a
            JOIN rrhh_import_batches b ON b.batch_id = a.batch_id
            WHERE b.status = 'complete'
        )
        WHERE rn = 1;
        CREATE INDEX temp.idx_tmp_actividad_fecha ON actividad_consolidada(fecha);
        CREATE INDEX temp.idx_tmp_actividad_legajo_fecha ON actividad_consolidada(legajo, fecha);
            """
        )
    if sanciones:
        await db.executescript(
            """
        CREATE TEMP TABLE sanciones_consolidadas AS
        SELECT *
        FROM (
            SELECT s.*,
                   ROW_NUMBER() OVER (
                       PARTITION BY s.legajo, COALESCE(s.inicio,''), COALESCE(s.fin,''), COALESCE(s.cod,''), COALESCE(s.creacion,''), COALESCE(s.descripcion,''), COALESCE(s.causa_sancion,''), COALESCE(s.descripcion_causa,'')
                       ORDER BY b.imported_at DESC, s.batch_id DESC, s.id DESC
                   ) rn
            FROM rrhh_sanciones s
            JOIN rrhh_import_batches b ON b.batch_id = s.batch_id
            WHERE b.status = 'complete'
        )
        WHERE rn = 1;
        CREATE INDEX temp.idx_tmp_sanciones_legajo ON sanciones_consolidadas(legajo);
            """
        )
    if fichadas:
        await db.executescript(
            """
        CREATE TEMP TABLE fichadas_consolidadas AS
        SELECT *
        FROM (
            SELECT f.*,
                   ROW_NUMBER() OVER (
                       PARTITION BY f.legajo, f.fecha_fichada, COALESCE(f.sentido,''), COALESCE(f.ubicacion,''), COALESCE(f.tipo_lectura,'')
                       ORDER BY b.imported_at DESC, f.batch_id DESC, f.id DESC
                   ) rn
            FROM rrhh_fichadas f
            JOIN rrhh_import_batches b ON b.batch_id = f.batch_id
            WHERE b.status = 'complete'
        )
        WHERE rn = 1;
        CREATE INDEX temp.idx_tmp_fichadas_fecha ON fichadas_consolidadas(fecha);
        CREATE INDEX temp.idx_tmp_fichadas_legajo ON fichadas_consolidadas(legajo);
        """
        )


@router.get("/legajero-funciones")
async def list_legajero_funciones(request: Request):
    auth = await _require_auth(request)
    today = date.today().isoformat()
    try:
        async with aiosqlite.connect(DB_PATH, timeout=SQLITE_BUSY_TIMEOUT_SECONDS) as db:
            await db.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
            db.row_factory = aiosqlite.Row
            await attach_auth_db(db)
            async with db.execute(
                """
                SELECT p.legajo, p.nombre, p.desc_unidad_organizativa unidad,
                       p.desc_sector_generico sector, p.desc_grupo_personal grupo_personal,
                       p.desc_funcion funcion_legajero
                FROM rrhh_legajero p
                WHERE p.batch_id = (
                    SELECT b.batch_id FROM rrhh_import_batches b
                    WHERE b.status = 'complete'
                      AND EXISTS (
                          SELECT 1 FROM rrhh_legajero l
                          WHERE l.batch_id = b.batch_id
                      )
                    ORDER BY imported_at DESC, batch_id DESC LIMIT 1
                )
                ORDER BY p.nombre COLLATE NOCASE, p.legajo
                """
            ) as cur:
                rows = [dict(row) for row in await cur.fetchall()]
            async with db.execute(
                """
                SELECT d.legajo, d.detalle_id, d.lote_id, l.funcion_descripcion,
                       l.fecha_inicio, l.fecha_fin, l.motivo, l.created_by,
                       COALESCE(NULLIF(TRIM(u.display_name), ''), l.created_by) created_by_display,
                       l.created_at
                FROM rrhh_funcion_cambio_detalle d
                JOIN rrhh_funcion_cambio_lotes l ON l.lote_id = d.lote_id
                LEFT JOIN authdb.auth_users u ON u.username = l.created_by
                WHERE d.estado = 'activo'
                  AND l.cancelled_at IS NULL
                  AND (l.fecha_fin IS NULL OR l.fecha_fin >= ?)
                ORDER BY d.legajo, l.fecha_inicio, d.detalle_id
                """,
                (today,),
            ) as cur:
                temporales_rows = [dict(row) for row in await cur.fetchall()]
            async with db.execute(
                """
                SELECT MIN(funcion_id) funcion_id, descripcion
                FROM (
                    SELECT funcion_id, descripcion
                    FROM rrhh_funciones_catalogo
                    WHERE active = 1
                    UNION ALL
                    SELECT NULL funcion_id, TRIM(l.desc_funcion) descripcion
                    FROM rrhh_legajero l
                    WHERE l.batch_id = (
                        SELECT b.batch_id FROM rrhh_import_batches b
                        WHERE b.status = 'complete'
                          AND EXISTS (
                              SELECT 1 FROM rrhh_legajero l2
                              WHERE l2.batch_id = b.batch_id
                          )
                        ORDER BY imported_at DESC, batch_id DESC LIMIT 1
                    )
                      AND TRIM(COALESCE(l.desc_funcion, '')) <> ''
                )
                GROUP BY descripcion
                ORDER BY descripcion COLLATE NOCASE
                """
            ) as cur:
                funciones = [dict(row) for row in await cur.fetchall()]
            async with db.execute(
                """
                SELECT l.lote_id, l.funcion_descripcion funcion, l.fecha_inicio, l.fecha_fin,
                       l.motivo, l.cantidad_legajos, l.created_by,
                       COALESCE(NULLIF(TRIM(u.display_name), ''), l.created_by) created_by_display,
                       l.created_at,
                       l.cancelled_by, l.cancelled_at, l.cancel_reason,
                       SUM(CASE WHEN d.estado = 'activo' THEN 1 ELSE 0 END) activos
                FROM rrhh_funcion_cambio_lotes l
                LEFT JOIN rrhh_funcion_cambio_detalle d ON d.lote_id = l.lote_id
                LEFT JOIN authdb.auth_users u ON u.username = l.created_by
                GROUP BY l.lote_id
                ORDER BY l.created_at DESC, l.lote_id DESC
                LIMIT 100
                """
            ) as cur:
                lotes = [dict(row) for row in await cur.fetchall()]
    except sqlite3.OperationalError as exc:
        if "database is locked" not in str(exc).lower():
            raise
        logger.exception("Base SQLite ocupada al consultar legajero-funciones.")
        write_usage_event(
            username=auth.get("username"),
            ip=request.client.host if request.client else "",
            module="novedades_cd",
            action="database_locked",
            action_text="Base ocupada al consultar funciones del legajero.",
            attention=True,
        )
        raise HTTPException(
            status_code=503,
            detail="La base esta ocupada procesando informacion. Reintente en unos segundos.",
        ) from exc
    temporales_by_legajo: dict[str, list[dict[str, Any]]] = {}
    for temporal in temporales_rows:
        estado = "programada" if str(temporal.get("fecha_inicio") or "") > today else "vigente"
        item = {
            "detalle_id": temporal.get("detalle_id"),
            "lote_id": temporal.get("lote_id"),
            "funcion": temporal.get("funcion_descripcion"),
            "fecha_inicio": temporal.get("fecha_inicio"),
            "fecha_fin": temporal.get("fecha_fin"),
            "estado": estado,
            "motivo": temporal.get("motivo"),
            "created_by": temporal.get("created_by"),
            "created_by_display": temporal.get("created_by_display") or temporal.get("created_by"),
            "created_at": temporal.get("created_at"),
        }
        temporales_by_legajo.setdefault(str(temporal.get("legajo") or ""), []).append(item)
    for row in rows:
        asignaciones = temporales_by_legajo.get(str(row.get("legajo") or ""), [])
        vigentes = [item for item in asignaciones if item["estado"] == "vigente"]
        futuras = [item for item in asignaciones if item["estado"] == "programada"]
        vigente = sorted(vigentes, key=lambda item: (item.get("fecha_inicio") or "", item.get("detalle_id") or 0), reverse=True)
        proxima = sorted(futuras, key=lambda item: (item.get("fecha_inicio") or "", item.get("detalle_id") or 0))
        row["temporales"] = asignaciones
        row["temporal_vigente"] = vigente[0] if vigente else None
        row["proxima_temporal"] = proxima[0] if proxima else None
        row["temporales_count"] = len(asignaciones)
        row["futuras_count"] = len(futuras)
        row["funcion_temporal_vigente"] = (vigente[0].get("funcion") if vigente else "") or ""
        row["proxima_funcion_temporal"] = (proxima[0].get("funcion") if proxima else "") or ""
        row["proxima_fecha_inicio"] = (proxima[0].get("fecha_inicio") if proxima else "") or ""
        row["temporal_cargado_por"] = (
            (vigente[0].get("created_by_display") if vigente else "")
            or (proxima[0].get("created_by_display") if proxima else "")
            or ""
        )
    return {
        "rows": rows,
        "funciones": funciones,
        "lotes": lotes,
        "can_edit": auth.get("role") in FULL_ACCESS_ROLES,
        "today": today,
    }


@router.post("/legajero-funciones/catalogo")
async def create_funcion_catalogo(req: FuncionCatalogoRequest, request: Request):
    auth = await _require_auth(request)
    _require_rrhh_write_role(auth)
    descripcion = _norm(req.descripcion)
    if not descripcion:
        raise HTTPException(status_code=400, detail="La descripcion de la funcion es obligatoria.")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA busy_timeout = 10000")
        await db.execute(
            """
            INSERT INTO rrhh_funciones_catalogo (descripcion, created_by, updated_by)
            VALUES (?, ?, ?)
            ON CONFLICT(descripcion) DO UPDATE SET active = 1, updated_by = excluded.updated_by,
                updated_at = CURRENT_TIMESTAMP
            """,
            (descripcion, auth["username"], auth["username"]),
        )
        await db.commit()
    return {"ok": True, "descripcion": descripcion}


@router.post("/legajero-funciones/cambios")
async def create_funcion_cambio(req: FuncionCambioRequest, request: Request):
    auth = await _require_auth(request)
    _require_rrhh_write_role(auth)
    funcion = _norm(req.funcion)
    motivo = _norm(req.motivo)
    legajos = list(dict.fromkeys(_norm_legajo(item) for item in req.legajos if _norm_legajo(item)))
    if not legajos:
        raise HTTPException(status_code=400, detail="Selecciona al menos un legajo.")
    if not funcion:
        raise HTTPException(status_code=400, detail="La funcion temporal es obligatoria.")
    if not motivo:
        raise HTTPException(status_code=400, detail="El motivo es obligatorio.")
    if req.fecha_fin and req.fecha_fin < req.fecha_inicio:
        raise HTTPException(status_code=400, detail="La fecha de fin no puede ser anterior a la fecha de inicio.")
    if req.conflicto not in {"omitir", "reemplazar"}:
        raise HTTPException(status_code=400, detail="Modo de conflicto invalido.")

    fecha_inicio = req.fecha_inicio.isoformat()
    fecha_fin = req.fecha_fin.isoformat() if req.fecha_fin else None
    placeholders = ",".join("?" for _ in legajos)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA busy_timeout = 10000")
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute(
            f"""
            SELECT legajo, nombre, desc_sector_generico, desc_funcion
            FROM rrhh_legajero
            WHERE batch_id = (
                SELECT batch_id FROM rrhh_import_batches
                WHERE status = 'complete'
                ORDER BY imported_at DESC, batch_id DESC LIMIT 1
            )
              AND legajo IN ({placeholders})
            """,
            tuple(legajos),
        ) as cur:
            personas = {row["legajo"]: dict(row) for row in await cur.fetchall()}
        desconocidos = [legajo for legajo in legajos if legajo not in personas]
        async with db.execute(
            f"""
            SELECT d.detalle_id, d.legajo, d.lote_id, l.funcion_descripcion,
                   l.fecha_inicio, l.fecha_fin
            FROM rrhh_funcion_cambio_detalle d
            JOIN rrhh_funcion_cambio_lotes l ON l.lote_id = d.lote_id
            WHERE d.estado = 'activo' AND l.cancelled_at IS NULL
              AND d.legajo IN ({placeholders})
              AND NOT (
                  COALESCE(l.fecha_fin, '9999-12-31') < ?
                  OR COALESCE(?, '9999-12-31') < l.fecha_inicio
              )
            """,
            (*legajos, fecha_inicio, fecha_fin),
        ) as cur:
            conflictos_rows = [dict(row) for row in await cur.fetchall()]
        conflictos_legajos = {row["legajo"] for row in conflictos_rows}
        if req.conflicto == "reemplazar" and conflictos_rows:
            detail_ids = [row["detalle_id"] for row in conflictos_rows]
            detail_placeholders = ",".join("?" for _ in detail_ids)
            await db.execute(
                f"""
                UPDATE rrhh_funcion_cambio_detalle
                SET estado = 'cancelado', cancelled_by = ?, cancelled_at = CURRENT_TIMESTAMP,
                    cancel_reason = 'Reemplazado por nueva asignacion'
                WHERE detalle_id IN ({detail_placeholders})
                """,
                (auth["username"], *detail_ids),
            )
        incluidos = [
            legajo for legajo in legajos
            if legajo in personas and (req.conflicto == "reemplazar" or legajo not in conflictos_legajos)
        ]
        if not incluidos:
            await db.rollback()
            return {
                "ok": False,
                "lote_id": None,
                "incluidos": [],
                "omitidos_conflicto": sorted(conflictos_legajos),
                "desconocidos": desconocidos,
            }
        await db.execute(
            """
            INSERT INTO rrhh_funciones_catalogo (descripcion, created_by, updated_by)
            VALUES (?, ?, ?)
            ON CONFLICT(descripcion) DO UPDATE SET active = 1, updated_by = excluded.updated_by,
                updated_at = CURRENT_TIMESTAMP
            """,
            (funcion, auth["username"], auth["username"]),
        )
        async with db.execute(
            "SELECT funcion_id FROM rrhh_funciones_catalogo WHERE descripcion = ? COLLATE NOCASE",
            (funcion,),
        ) as cur:
            funcion_id = (await cur.fetchone())["funcion_id"]
        cursor = await db.execute(
            """
            INSERT INTO rrhh_funcion_cambio_lotes (
                funcion_id, funcion_descripcion, fecha_inicio, fecha_fin, motivo,
                cantidad_legajos, created_by
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (funcion_id, funcion, fecha_inicio, fecha_fin, motivo, len(incluidos), auth["username"]),
        )
        lote_id = cursor.lastrowid
        await db.executemany(
            """
            INSERT INTO rrhh_funcion_cambio_detalle (
                lote_id, legajo, nombre_snapshot, sector_snapshot, funcion_maestra_snapshot
            ) VALUES (?, ?, ?, ?, ?)
            """,
            [
                (
                    lote_id,
                    legajo,
                    personas[legajo].get("nombre"),
                    personas[legajo].get("desc_sector_generico"),
                    personas[legajo].get("desc_funcion"),
                )
                for legajo in incluidos
            ],
        )
        await db.commit()
    return {
        "ok": True,
        "lote_id": lote_id,
        "incluidos": incluidos,
        "omitidos_conflicto": sorted(conflictos_legajos) if req.conflicto == "omitir" else [],
        "reemplazados": sorted(conflictos_legajos) if req.conflicto == "reemplazar" else [],
        "desconocidos": desconocidos,
    }


@router.post("/legajero-funciones/lotes/{lote_id}/cancelar")
async def cancel_funcion_cambio_lote(lote_id: int, req: FuncionCambioCancelRequest, request: Request):
    auth = await _require_auth(request)
    _require_rrhh_write_role(auth)
    motivo = _norm(req.motivo)
    if not motivo:
        raise HTTPException(status_code=400, detail="El motivo de cancelacion es obligatorio.")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("PRAGMA busy_timeout = 10000")
        cursor = await db.execute(
            """
            UPDATE rrhh_funcion_cambio_lotes
            SET cancelled_by = ?, cancelled_at = CURRENT_TIMESTAMP, cancel_reason = ?
            WHERE lote_id = ? AND cancelled_at IS NULL
            """,
            (auth["username"], motivo, lote_id),
        )
        if cursor.rowcount == 0:
            await db.rollback()
            raise HTTPException(status_code=404, detail="Lote inexistente o ya cancelado.")
        await db.execute(
            """
            UPDATE rrhh_funcion_cambio_detalle
            SET estado = 'cancelado', cancelled_by = ?, cancelled_at = CURRENT_TIMESTAMP,
                cancel_reason = ?
            WHERE lote_id = ? AND estado = 'activo'
            """,
            (auth["username"], motivo, lote_id),
        )
        await db.commit()
    return {"ok": True, "lote_id": lote_id}


@router.post("/legajero-funciones/exportar")
async def export_legajero_funciones(req: LegajeroExportRequest, request: Request):
    await _require_auth(request)
    try:
        import xlsxwriter
    except ImportError as exc:
        raise HTTPException(status_code=500, detail="Falta instalar xlsxwriter para exportar XLSX.") from exc
    rows = req.rows[:10000]
    columns = [
        ("legajo", "Legajo"),
        ("nombre", "Nombre"),
        ("sector", "Sector"),
        ("unidad", "Unidad"),
        ("grupo_personal", "Grupo Personal"),
        ("funcion_legajero", "Funcion Legajero"),
        ("funcion_temporal_vigente", "Temporal vigente"),
        ("vigente_vigencia", "Vigencia vigente"),
        ("vigente_cargado_por", "Vigente cargado por"),
        ("proxima_funcion_temporal", "Proxima temporal"),
        ("proxima_vigencia", "Vigencia proxima"),
        ("proxima_cargado_por", "Proxima cargada por"),
        ("temporales_count", "Asignaciones temporales"),
    ]
    output = io.BytesIO()
    workbook = xlsxwriter.Workbook(output, {"in_memory": True})
    worksheet = workbook.add_worksheet("Legajero")
    header_fmt = workbook.add_format({
        "bold": True, "bg_color": "#1F7A4D", "font_color": "#FFFFFF",
        "border": 1, "align": "center",
    })
    text_fmt = workbook.add_format({"border": 1})
    for col_idx, (_, label) in enumerate(columns):
        worksheet.write(0, col_idx, label, header_fmt)
    for row_idx, row in enumerate(rows, start=1):
        for col_idx, (key, _) in enumerate(columns):
            worksheet.write(row_idx, col_idx, str(row.get(key) or ""), text_fmt)
    for col_idx, (key, label) in enumerate(columns):
        max_len = max([len(label), *(len(str(row.get(key) or "")) for row in rows[:1000])])
        worksheet.set_column(col_idx, col_idx, min(max(max_len + 2, 12), 48))
    worksheet.freeze_panes(1, 0)
    worksheet.autofilter(0, 0, max(len(rows), 1), len(columns) - 1)
    workbook.close()
    output.seek(0)
    filename = f"legajero_funciones_{date.today().isoformat()}.xlsx"
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/config")
async def get_config(request: Request):
    auth = await _require_auth(request)
    latest_folder = None
    watch_inbox = _watch_inbox()
    if SOURCE_ROOT.exists():
        try:
            latest_folder = str(_find_latest_folder())
        except Exception:
            latest_folder = None
    return {
        "role": auth.get("role"),
        "data_scope": auth.get("rrhh_scope", "operativo"),
        "data_sectors": auth.get("rrhh_sectors", []),
        "can_import": auth.get("role") in IMPORT_ROLES,
        "can_see_gerencia": _can_see_gerencia(auth),
        "source_root": str(SOURCE_ROOT),
        "latest_folder": latest_folder,
        "watch": {
            "enabled": _env_bool("RRHH_WATCH_ENABLED", False),
            "inbox": str(watch_inbox) if watch_inbox else None,
            "imported": str(_watch_imported_dir(watch_inbox)) if watch_inbox else None,
            "error": str(_watch_error_dir(watch_inbox)) if watch_inbox else None,
            "import_log_dir": str(_rrhh_import_log_dir()),
            "poll_seconds": _env_int("RRHH_WATCH_POLL_SECONDS", 60, minimum=10, maximum=3600),
            "stability_seconds": _env_int("RRHH_WATCH_STABILITY_SECONDS", 30, minimum=5, maximum=3600),
        },
    }


@router.get("/batches")
async def list_batches(request: Request):
    await _require_auth(request)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            """
            SELECT batch_id, batch_key, source_dir, imported_by, imported_at, status,
                   files_json, summary_json, error,
                   fecha_min, fecha_max, actividad_registros
            FROM (
                SELECT b.batch_id, b.batch_key, b.source_dir, b.imported_by, b.imported_at, b.status,
                       b.files_json, b.summary_json, b.error,
                       MIN(a.fecha) fecha_min,
                       MAX(a.fecha) fecha_max,
                       COUNT(a.id) actividad_registros
                FROM rrhh_import_batches b
                LEFT JOIN rrhh_actividad_diaria a ON a.batch_id = b.batch_id
                GROUP BY b.batch_id
            )
            ORDER BY CASE WHEN fecha_max IS NULL THEN 1 ELSE 0 END,
                     fecha_max DESC,
                     imported_at DESC,
                     batch_id DESC
            LIMIT 20
            """
        ) as cur:
            rows = [dict(row) for row in await cur.fetchall()]
    for row in rows:
        row["files"] = json.loads(row.pop("files_json") or "{}")
        row["summary"] = json.loads(row.pop("summary_json") or "{}")
        if "advertencias_calidad" not in row["summary"]:
            async with aiosqlite.connect(DB_PATH) as db:
                db.row_factory = aiosqlite.Row
                async with db.execute(
                    """
                    SELECT legajo, COALESCE(NULLIF(TRIM(nombre), ''), 'Sin nombre') nombre,
                           COALESCE(NULLIF(TRIM(desc_posicion), ''), NULLIF(TRIM(desc_funcion), ''), '') referencia
                    FROM rrhh_legajero
                    WHERE batch_id = ?
                      AND (
                        TRIM(COALESCE(desc_sector_generico, '')) = ''
                        OR TRIM(COALESCE(desc_funcion, '')) = ''
                      )
                    ORDER BY legajo
                    LIMIT 25
                    """,
                    (row["batch_id"],),
                ) as cur:
                    missing_master = [dict(item) for item in await cur.fetchall()]
                async with db.execute(
                    """
                    SELECT COUNT(*) c
                    FROM rrhh_legajero
                    WHERE batch_id = ?
                      AND (
                        TRIM(COALESCE(desc_sector_generico, '')) = ''
                        OR TRIM(COALESCE(desc_funcion, '')) = ''
                      )
                    """,
                    (row["batch_id"],),
                ) as cur:
                    missing_master_count = (await cur.fetchone())["c"]
                async with db.execute(
                    """
                    SELECT a.legajo,
                           COALESCE(NULLIF(TRIM(l.nombre), ''), NULLIF(TRIM(a.empleado), ''), 'Sin nombre') nombre,
                           COUNT(*) registros,
                           SUM(CASE WHEN COALESCE(a.ausentismo_contabiliza, 0) = 1 THEN 1 ELSE 0 END) ausencias
                    FROM rrhh_actividad_diaria a
                    LEFT JOIN rrhh_legajero l ON l.batch_id = a.batch_id AND l.legajo = a.legajo
                    WHERE a.batch_id = ?
                      AND COALESCE(NULLIF(TRIM(l.desc_sector_generico), ''), NULLIF(TRIM(a.sector), '')) IS NULL
                    GROUP BY a.legajo, nombre
                    ORDER BY ausencias DESC, registros DESC, a.legajo
                    LIMIT 25
                    """,
                    (row["batch_id"],),
                ) as cur:
                    missing_activity = [dict(item) for item in await cur.fetchall()]
                async with db.execute(
                    """
                    SELECT COUNT(DISTINCT a.legajo) legajos, COUNT(*) registros
                    FROM rrhh_actividad_diaria a
                    LEFT JOIN rrhh_legajero l ON l.batch_id = a.batch_id AND l.legajo = a.legajo
                    WHERE a.batch_id = ?
                      AND COALESCE(NULLIF(TRIM(l.desc_sector_generico), ''), NULLIF(TRIM(a.sector), '')) IS NULL
                    """,
                    (row["batch_id"],),
                ) as cur:
                    missing_activity_count = dict(await cur.fetchone())
            row["summary"]["advertencias_calidad"] = {
                "legajero_sin_sector_o_cargo": int(missing_master_count or 0),
                "legajero_sin_sector_o_cargo_muestra": missing_master,
                "actividad_sin_sector_legajos": int(missing_activity_count.get("legajos") or 0),
                "actividad_sin_sector_registros": int(missing_activity_count.get("registros") or 0),
                "actividad_sin_sector_muestra": missing_activity,
            }
    return {"batches": rows}


@router.post("/import/latest")
async def import_latest(req: ImportFolderRequest, request: Request):
    auth = await _require_auth(request)
    _require_import_role(auth)
    folder = _find_latest_folder()
    batch_key = req.batch_key or folder.name
    try:
        result = await _import_folder_locked(folder, batch_key, auth.get("username", ""), req.force)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return result


@router.post("/import/folder")
async def import_folder(req: ImportFolderRequest, request: Request):
    auth = await _require_auth(request)
    _require_import_role(auth)
    folder = Path(req.folder_path or "").expanduser()
    if not folder.exists() or not folder.is_dir():
        raise HTTPException(status_code=400, detail="La carpeta indicada no existe.")
    batch_key = req.batch_key or folder.name
    try:
        result = await _import_folder_locked(folder, batch_key, auth.get("username", ""), req.force)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return result


@router.post("/import/oracle-actividad")
async def import_oracle_actividad(req: ImportOracleActividadRequest, request: Request):
    auth = await _require_auth(request)
    _require_import_role(auth)
    fecha_operativa = (req.fecha_operativa or date.today() - timedelta(days=1)).isoformat()
    try:
        return await _import_oracle_activity_locked(fecha_operativa, auth.get("username", ""), req.force)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/resumen")
async def get_resumen(request: Request, batch_id: int | None = None):
    auth = await _require_auth(request)
    batch_id = await _resolve_batch_id(batch_id)
    vis_legajero = _visibility_sql(auth, sector_expression="desc_sector_generico")
    vis_actividad = _visibility_sql(auth, sector_expression="sector")
    vis_sanciones = _visibility_sql(auth, sector_expression="desc_unidad_organizativa")
    vis_fichadas = _visibility_sql(auth, "f", "COALESCE(l.desc_sector_generico, '')")
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        queries = {
            "empleados": f"SELECT COUNT(DISTINCT legajo) v FROM rrhh_legajero WHERE batch_id = ? AND {vis_legajero}",
            "actividad": f"SELECT COUNT(*) v FROM rrhh_actividad_diaria WHERE batch_id = ? AND {vis_actividad}",
            "ausencias": f"SELECT COUNT(*) v FROM rrhh_actividad_diaria WHERE batch_id = ? AND {vis_actividad} AND COALESCE(ausentismo_contabiliza,0) = 1",
            "horas_trabajadas": f"SELECT COALESCE(SUM(hs_trab),0) v FROM rrhh_actividad_diaria WHERE batch_id = ? AND {vis_actividad}",
            "horas_extra": f"SELECT COALESCE(SUM(hs_ext_realiz + hs_50_autorizadas + hs_100),0) v FROM rrhh_actividad_diaria WHERE batch_id = ? AND {vis_actividad}",
            "llegadas_tarde": f"SELECT COUNT(*) v FROM rrhh_actividad_diaria WHERE batch_id = ? AND {vis_actividad} AND tarde > 0",
            "fichadas": f"SELECT COUNT(*) v FROM rrhh_fichadas f LEFT JOIN rrhh_legajero l ON l.batch_id = f.batch_id AND l.legajo = f.legajo WHERE f.batch_id = ? AND {vis_fichadas}",
            "sanciones": f"SELECT COUNT(*) v FROM rrhh_sanciones WHERE batch_id = ? AND {vis_sanciones}",
        }
        metrics = {}
        for key, sql in queries.items():
            async with db.execute(sql, (batch_id,)) as cur:
                metrics[key] = (await cur.fetchone())["v"]
        async with db.execute(
            f"""
            SELECT COALESCE(l.desc_sector_generico, a.sector, 'Sin sector') sector,
                   COUNT(DISTINCT a.legajo) empleados,
                   SUM(CASE WHEN COALESCE(a.ausentismo_contabiliza,0) = 1 THEN 1 ELSE 0 END) ausencias,
                   ROUND(SUM(a.hs_trab), 1) horas_trabajadas,
                   ROUND(SUM(a.hs_ext_realiz + a.hs_50_autorizadas + a.hs_100), 1) horas_extra,
                   SUM(CASE WHEN a.tarde > 0 THEN 1 ELSE 0 END) llegadas_tarde
            FROM rrhh_actividad_diaria a
            LEFT JOIN rrhh_legajero l ON l.batch_id = a.batch_id AND l.legajo = a.legajo
            WHERE a.batch_id = ? AND {_visibility_sql(auth, 'a', 'COALESCE(l.desc_sector_generico, a.sector)')}
            GROUP BY sector
            ORDER BY ausencias DESC, empleados DESC
            LIMIT 20
            """,
            (batch_id,),
        ) as cur:
            sectores = [dict(row) for row in await cur.fetchall()]
        async with db.execute(
            "SELECT * FROM rrhh_import_batches WHERE batch_id = ?",
            (batch_id,),
        ) as cur:
            batch = dict(await cur.fetchone())
    batch["files"] = json.loads(batch.pop("files_json") or "{}")
    batch["summary"] = json.loads(batch.pop("summary_json") or "{}")
    return {"batch": batch, "metrics": metrics, "sectores": sectores, "restricted": not _can_see_all(auth)}


@router.get("/rango-sugerido")
async def get_rango_sugerido(request: Request, batch_id: int | None = None):
    auth = await _require_auth(request)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await _ensure_consolidated_temp(db)
        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT MIN(a.fecha) fecha_min, MAX(a.fecha) fecha_max
            FROM actividad_consolidada a
            LEFT JOIN latest_legajero l ON l.legajo = a.legajo
            WHERE {_visibility_sql(auth, "a", "COALESCE(l.desc_sector_generico, a.sector)")}
            """,
            (),
        ) as cur:
            row = dict(await cur.fetchone())
    fecha_max = row.get("fecha_max")
    fecha_min = row.get("fecha_min")
    suggested_from = fecha_min
    if fecha_max:
        try:
            max_dt = datetime.strptime(fecha_max, "%Y-%m-%d").date()
            min_dt = datetime.strptime(fecha_min, "%Y-%m-%d").date() if fecha_min else max_dt
            from_dt = max(max_dt - timedelta(days=6), min_dt)
            suggested_from = from_dt.isoformat()
        except ValueError:
            suggested_from = fecha_min
    return {
        "batch_id": None,
        "data_range": {"fecha_desde": fecha_min, "fecha_hasta": fecha_max},
        "suggested_range": {"fecha_desde": suggested_from, "fecha_hasta": fecha_max},
    }


@router.get("/filtros")
async def get_filtros_novedades(request: Request):
    auth = await _require_auth(request)
    filter_vis = _visibility_sql(auth, "l", "l.desc_sector_generico")
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await _ensure_consolidated_temp(db)
        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT MIN(a.fecha) fecha_desde, MAX(a.fecha) fecha_hasta
            FROM actividad_consolidada a
            LEFT JOIN latest_legajero l ON l.legajo = a.legajo
            WHERE {_visibility_sql(auth, "a", "COALESCE(l.desc_sector_generico, a.sector)")}
            """,
            (),
        ) as cur:
            data_range = dict(await cur.fetchone())
        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT DISTINCT l.desc_sector_generico value
            FROM latest_legajero l
            WHERE {filter_vis} AND TRIM(COALESCE(l.desc_sector_generico,'')) <> ''
            ORDER BY value
            """,
            (),
        ) as cur:
            sectores = [row["value"] for row in await cur.fetchall()]
        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT DISTINCT l.desc_funcion value
            FROM latest_legajero l
            WHERE {filter_vis} AND TRIM(COALESCE(l.desc_funcion,'')) <> ''
            ORDER BY value
            """,
            (),
        ) as cur:
            cargos = [row["value"] for row in await cur.fetchall()]
        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT DISTINCT l.desc_grupo_personal value
            FROM latest_legajero l
            WHERE {filter_vis} AND TRIM(COALESCE(l.desc_grupo_personal,'')) <> ''
            ORDER BY value
            """,
            (),
        ) as cur:
            grupos = [row["value"] for row in await cur.fetchall()]
        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT DISTINCT TRIM(a.motivo) value
            FROM actividad_consolidada a
            LEFT JOIN latest_legajero l ON l.legajo = a.legajo
            WHERE {_visibility_sql(auth, "a", "COALESCE(l.desc_sector_generico, a.sector)")}
              AND COALESCE(a.ausentismo_contabiliza,0) = 1
              AND TRIM(COALESCE(a.motivo,'')) <> ''
            ORDER BY value
            """,
            (),
        ) as cur:
            motivos = [row["value"] for row in await cur.fetchall()]
    return {
        "restricted": not _can_see_all(auth),
        "data_range": data_range,
        "filters": {
            "sectores": sectores,
            "cargos": cargos,
            "grupos": grupos,
            "motivos": motivos,
        },
    }


@router.get("/indicadores")
async def get_indicadores(
    request: Request,
    batch_id: int | None = None,
    fecha_desde: str = "",
    fecha_hasta: str = "",
    sector: str = "ALL",
    cargo: str = "ALL",
    grupo: str = "ALL",
    motivo: str = "ALL",
    persona: str = "",
):
    auth = await _require_auth(request)
    sectores_sel = _multi_query_values(request, "sector", sector)
    cargos_sel = _multi_query_values(request, "cargo", cargo)
    grupos_sel = _multi_query_values(request, "grupo", grupo)
    motivos_sel = _multi_query_values(request, "motivo", motivo)

    where = [_visibility_sql(auth, "a", "COALESCE(l.desc_sector_generico, a.sector)")]
    params: list[Any] = []
    if fecha_desde:
        where.append("a.fecha >= ?")
        params.append(fecha_desde)
    if fecha_hasta:
        where.append("a.fecha <= ?")
        params.append(fecha_hasta)
    _append_multi_filter(where, params, "COALESCE(l.desc_sector_generico, a.sector)", sectores_sel)
    _append_multi_filter(where, params, "COALESCE(l.desc_funcion, '')", cargos_sel)
    _append_multi_filter(where, params, "COALESCE(l.desc_grupo_personal, '')", grupos_sel)
    _append_multi_filter(where, params, "COALESCE(NULLIF(TRIM(a.motivo), ''), 'Sin motivo')", motivos_sel)
    _append_persona_filter(where, params, persona, record_alias="a", name_columns=("a.empleado",))
    where_sql = " AND ".join(where)
    scheduled_a = _scheduled_day_sql("a")
    scheduled_af = _scheduled_day_sql("af")

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await _ensure_consolidated_temp(db)

        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT
                COUNT(DISTINCT a.legajo) empleados,
                SUM(CASE WHEN {scheduled_a} THEN 1 ELSE 0 END) registros,
                SUM(CASE WHEN COALESCE(a.ausentismo_contabiliza,0) = 1 THEN 1 ELSE 0 END) ausencias,
                SUM(CASE WHEN a.ausentismo_clasificacion = 'CONTROLADO' THEN 1 ELSE 0 END) ausencias_controladas,
                SUM(CASE WHEN a.ausentismo_clasificacion = 'NO CONTROLADO' THEN 1 ELSE 0 END) ausencias_no_controladas,
                SUM(CASE WHEN a.ausentismo_clasificacion = 'NO CONSIDERAR' THEN 1 ELSE 0 END) ausencias_no_considerar,
                SUM(CASE WHEN a.ausentismo_clasificacion = 'SIN CLASIFICAR' THEN 1 ELSE 0 END) ausencias_sin_clasificar,
                SUM(CASE WHEN a.tarde > 0 THEN 1 ELSE 0 END) llegadas_tarde,
                ROUND(COALESCE(SUM(a.hs_trab),0), 1) horas_trabajadas,
                ROUND(COALESCE(SUM(a.hs_ext_realiz + a.hs_50_autorizadas + a.hs_100),0), 1) horas_extra,
                ROUND(
                    SUM(CASE WHEN COALESCE(a.ausentismo_contabiliza,0) = 1 THEN 1 ELSE 0 END) * 100.0 / NULLIF(SUM(CASE WHEN {scheduled_a} THEN 1 ELSE 0 END), 0),
                    1
                ) ausentismo_pct
            FROM actividad_consolidada a
            LEFT JOIN latest_legajero l ON l.legajo = a.legajo
            WHERE {where_sql}
            """,
            tuple(params),
        ) as cur:
            kpis = dict(await cur.fetchone())

        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT MIN(a.fecha) fecha_desde, MAX(a.fecha) fecha_hasta
            FROM actividad_consolidada a
            LEFT JOIN latest_legajero l ON l.legajo = a.legajo
            WHERE {_visibility_sql(auth, "a", "COALESCE(l.desc_sector_generico, a.sector)")}
            """,
            (),
        ) as cur:
            data_range = dict(await cur.fetchone())

        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT a.fecha label,
                   SUM(CASE WHEN {scheduled_a} THEN 1 ELSE 0 END) registros,
                   SUM(CASE WHEN COALESCE(a.ausentismo_contabiliza,0) = 1 THEN 1 ELSE 0 END) ausencias,
                   SUM(CASE WHEN a.ausentismo_clasificacion = 'CONTROLADO' THEN 1 ELSE 0 END) ausencias_controladas,
                   SUM(CASE WHEN a.ausentismo_clasificacion = 'NO CONTROLADO' THEN 1 ELSE 0 END) ausencias_no_controladas,
                   SUM(CASE WHEN a.tarde > 0 THEN 1 ELSE 0 END) llegadas_tarde,
                   ROUND(SUM(a.hs_ext_realiz + a.hs_50_autorizadas + a.hs_100), 1) horas_extra
            FROM actividad_consolidada a
            LEFT JOIN latest_legajero l ON l.legajo = a.legajo
            WHERE {where_sql}
            GROUP BY a.fecha
            ORDER BY a.fecha
            """,
            tuple(params),
        ) as cur:
            diario = [dict(row) for row in await cur.fetchall()]

        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT COALESCE(NULLIF(TRIM(l.desc_sector_generico), ''), NULLIF(TRIM(a.sector), ''), 'Sin sector') label,
                   SUM(CASE WHEN {scheduled_a} THEN 1 ELSE 0 END) registros,
                   COUNT(DISTINCT a.legajo) empleados,
                   SUM(CASE WHEN COALESCE(a.ausentismo_contabiliza,0) = 1 THEN 1 ELSE 0 END) ausencias,
                   ROUND(SUM(a.hs_trab), 1) horas_trabajadas,
                   ROUND(SUM(a.hs_ext_realiz + a.hs_50_autorizadas + a.hs_100), 1) horas_extra,
                   SUM(CASE WHEN a.tarde > 0 THEN 1 ELSE 0 END) llegadas_tarde
            FROM actividad_consolidada a
            LEFT JOIN latest_legajero l ON l.legajo = a.legajo
            WHERE {where_sql}
              AND COALESCE(NULLIF(TRIM(l.desc_sector_generico), ''), NULLIF(TRIM(a.sector), '')) IS NOT NULL
            GROUP BY label
            ORDER BY ausencias DESC, horas_extra DESC
            LIMIT 12
            """,
            tuple(params),
        ) as cur:
            por_sector = [dict(row) for row in await cur.fetchall()]

        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT COALESCE(NULLIF(TRIM(l.desc_funcion), ''), NULLIF(TRIM(l.desc_posicion), ''), 'Sin cargo') || ' / ' ||
                   COALESCE(NULLIF(TRIM(l.desc_sector_generico), ''), NULLIF(TRIM(a.sector), ''), 'Sin sector') label,
                   SUM(CASE WHEN {scheduled_a} THEN 1 ELSE 0 END) registros,
                   COUNT(DISTINCT a.legajo) empleados,
                   SUM(CASE WHEN COALESCE(a.ausentismo_contabiliza,0) = 1 THEN 1 ELSE 0 END) ausencias,
                   ROUND(SUM(a.hs_trab), 1) horas_trabajadas,
                   ROUND(SUM(a.hs_ext_realiz + a.hs_50_autorizadas + a.hs_100), 1) horas_extra,
                   SUM(CASE WHEN a.tarde > 0 THEN 1 ELSE 0 END) llegadas_tarde
            FROM actividad_consolidada a
            LEFT JOIN latest_legajero l ON l.legajo = a.legajo
            WHERE {where_sql}
              AND COALESCE(NULLIF(TRIM(l.desc_sector_generico), ''), NULLIF(TRIM(a.sector), '')) IS NOT NULL
            GROUP BY label
            ORDER BY ausencias DESC, horas_extra DESC
            LIMIT 18
            """,
            tuple(params),
        ) as cur:
            por_sector_cargo = [dict(row) for row in await cur.fetchall()]

        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT TRIM(a.motivo) label,
                   COUNT(*) eventos
            FROM actividad_consolidada a
            LEFT JOIN latest_legajero l ON l.legajo = a.legajo
            WHERE {where_sql}
            GROUP BY label
            HAVING TRIM(COALESCE(label, '')) <> '' AND eventos > 0
            ORDER BY eventos DESC
            LIMIT 10
            """,
            tuple(params),
        ) as cur:
            motivos = [dict(row) for row in await cur.fetchall()]

        ranking_sancion_filters = [_visibility_sql(auth, "s", "COALESCE(l.desc_sector_generico, s.desc_unidad_organizativa, '')")]
        ranking_sancion_params: list[Any] = []
        if fecha_desde:
            ranking_sancion_filters.append("COALESCE(s.creacion, s.inicio) >= ?")
            ranking_sancion_params.append(fecha_desde)
        if fecha_hasta:
            ranking_sancion_filters.append("COALESCE(s.creacion, s.inicio) <= ?")
            ranking_sancion_params.append(fecha_hasta)
        ranking_sancion_filters.append(f"TRIM(s.descripcion) IN ({', '.join('?' for _ in REAL_SANCIONES)})")
        ranking_sancion_params.extend(REAL_SANCIONES)
        ranking_cte = f"""
            actividad_filtrada AS (
                SELECT a.*, COALESCE(l.desc_sector_generico, a.sector, 'Sin sector') unidad,
                       COALESCE(NULLIF(TRIM(l.desc_funcion), ''), 'Sin cargo') funcion,
                       COALESCE(NULLIF(TRIM(l.desc_grupo_personal), ''), '') grupo_personal,
                       COALESCE(NULLIF(TRIM(l.desc_area_personal), ''), '') area_personal
                FROM actividad_consolidada a
                LEFT JOIN latest_legajero l ON l.legajo = a.legajo
                WHERE {where_sql}
            )
        """
        async with db.execute(
            f"""
            {_with_consolidated(ranking_cte)},
            motivos_aus AS (
                SELECT legajo, GROUP_CONCAT(label, ', ') motivos_aus
                FROM (
                    SELECT legajo, TRIM(motivo) || '(' || COUNT(*) || ')' label
                    FROM actividad_filtrada
                    WHERE COALESCE(ausentismo_contabiliza,0) = 1
                      AND TRIM(COALESCE(motivo,'')) <> ''
                    GROUP BY legajo, TRIM(motivo)
                    ORDER BY COUNT(*) DESC, TRIM(motivo)
                )
                GROUP BY legajo
            ),
            otros_motivos AS (
                SELECT legajo, GROUP_CONCAT(label, ', ') otros_motivos
                FROM (
                    SELECT legajo, TRIM(motivo) || '(' || COUNT(*) || ')' label
                    FROM actividad_filtrada
                    WHERE COALESCE(ausentismo_contabiliza,0) = 0
                      AND ausentismo_clasificacion <> 'SIN NOVEDAD'
                      AND TRIM(COALESCE(motivo,'')) <> ''
                    GROUP BY legajo, TRIM(motivo)
                    ORDER BY COUNT(*) DESC, TRIM(motivo)
                )
                GROUP BY legajo
            ),
            sanciones_legajo AS (
                SELECT legajo, SUM(c) c_sanc, GROUP_CONCAT(label, ', ') tipo_sancion
                FROM (
                    SELECT s.legajo, COALESCE(NULLIF(TRIM(s.descripcion), ''), 'Sin descripcion') label, COUNT(*) c
                    FROM sanciones_consolidadas s
                    LEFT JOIN latest_legajero l ON l.legajo = s.legajo
                    WHERE {" AND ".join(ranking_sancion_filters)}
                    GROUP BY s.legajo, label
                    ORDER BY COUNT(*) DESC, label
                )
                GROUP BY legajo
            )
            SELECT af.legajo,
                   COALESCE(MAX(NULLIF(TRIM(af.empleado), '')), '') empleado,
                   MAX(af.funcion) funcion,
                   MAX(af.unidad) unidad,
                   COUNT(DISTINCT af.fecha) dias_reg,
                   SUM(CASE WHEN {scheduled_af} THEN 1 ELSE 0 END) dias_programados,
                   SUM(CASE WHEN TRIM(COALESCE(af.motivo,'')) <> ''
                              OR COALESCE(NULLIF(TRIM(af.aus_pres_codigo), ''), '0') <> '0'
                            THEN 1 ELSE 0 END) dias_novedad,
                   SUM(CASE WHEN (TRIM(COALESCE(af.motivo,'')) <> ''
                                  OR COALESCE(NULLIF(TRIM(af.aus_pres_codigo), ''), '0') <> '0')
                              AND COALESCE(af.ausentismo_contabiliza,0) = 0
                            THEN 1 ELSE 0 END) dias_no_considerar,
                   SUM(CASE WHEN COALESCE(af.ausentismo_contabiliza,0) = 1 THEN 1 ELSE 0 END) dias_aus,
                   ROUND(SUM(CASE WHEN COALESCE(af.ausentismo_contabiliza,0) = 1 THEN 1 ELSE 0 END) * 100.0 / NULLIF(SUM(CASE WHEN {scheduled_af} THEN 1 ELSE 0 END), 0), 1) pct_aus,
                   SUM(CASE WHEN af.ausentismo_clasificacion = 'CONTROLADO' THEN 1 ELSE 0 END) ctrl,
                   SUM(CASE WHEN af.ausentismo_clasificacion = 'NO CONTROLADO' THEN 1 ELSE 0 END) no_ctrl,
                   COALESCE(MAX(ma.motivos_aus), '') motivos_aus,
                   COALESCE(MAX(om.otros_motivos), '') otros_motivos,
                   ROUND(SUM(af.hs_trab), 1) hs_trab,
                   SUM(CASE WHEN (af.hs_ext_realiz + af.hs_50_autorizadas + af.hs_100) > 0 THEN 1 ELSE 0 END) dias_che,
                   SUM(CASE WHEN af.hs_50_autorizadas > 0 THEN 1 ELSE 0 END) dias_he_50,
                   SUM(CASE WHEN af.hs_100 > 0 THEN 1 ELSE 0 END) dias_he_100,
                   ROUND(SUM(af.hs_50_autorizadas), 1) hs_50,
                   ROUND(SUM(af.hs_100), 1) hs_100,
                   ROUND(SUM(af.hs_ext_realiz + af.hs_50_autorizadas + af.hs_100), 1) hs_extra,
                   ROUND(SUM(af.hs_fer), 1) hs_fer,
                   ROUND(SUM(af.rec_noct), 1) rec_noct,
                   SUM(CASE WHEN af.tarde > 0 THEN 1 ELSE 0 END) c_tarde,
                   ROUND(SUM(af.tarde) * 60, 0) min_tarde,
                   0 paus_30,
                   COALESCE(MAX(sl.c_sanc), 0) c_sanc,
                   COALESCE(MAX(sl.tipo_sancion), '') tipo_sancion,
                   MAX(af.grupo_personal) grupo_personal,
                   MAX(af.area_personal) area_personal
            FROM actividad_filtrada af
            LEFT JOIN motivos_aus ma ON ma.legajo = af.legajo
            LEFT JOIN otros_motivos om ON om.legajo = af.legajo
            LEFT JOIN sanciones_legajo sl ON sl.legajo = af.legajo
            GROUP BY af.legajo
            ORDER BY pct_aus DESC, dias_aus DESC, c_tarde DESC, hs_extra DESC
            LIMIT 1000
            """,
            tuple(params + ranking_sancion_params),
        ) as cur:
            ranking = [dict(row) for row in await cur.fetchall()]

        s_where = [_visibility_sql(auth, "s", "COALESCE(l.desc_sector_generico, s.desc_unidad_organizativa, '')")]
        s_params: list[Any] = []
        if fecha_desde:
            s_where.append("COALESCE(s.creacion, s.inicio) >= ?")
            s_params.append(fecha_desde)
        if fecha_hasta:
            s_where.append("COALESCE(s.creacion, s.inicio) <= ?")
            s_params.append(fecha_hasta)
        _append_multi_filter(s_where, s_params, "COALESCE(l.desc_sector_generico, s.desc_unidad_organizativa, '')", sectores_sel)
        _append_multi_filter(s_where, s_params, "COALESCE(l.desc_funcion, '')", cargos_sel)
        _append_multi_filter(s_where, s_params, "COALESCE(l.desc_grupo_personal, '')", grupos_sel)
        _append_persona_filter(s_where, s_params, persona, record_alias="s", name_columns=("s.nombre",))
        s_where.append(f"TRIM(s.descripcion) IN ({', '.join('?' for _ in REAL_SANCIONES)})")
        s_params.extend(REAL_SANCIONES)
        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT COALESCE(NULLIF(TRIM(s.descripcion), ''), 'Sin descripcion') label,
                   COUNT(*) eventos
            FROM sanciones_consolidadas s
            LEFT JOIN latest_legajero l ON l.legajo = s.legajo
            WHERE {" AND ".join(s_where)}
            GROUP BY label
            ORDER BY eventos DESC
            LIMIT 10
            """,
            tuple(s_params),
        ) as cur:
            sanciones = [dict(row) for row in await cur.fetchall()]
        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT COUNT(*) sanciones
            FROM sanciones_consolidadas s
            LEFT JOIN latest_legajero l ON l.legajo = s.legajo
            WHERE {" AND ".join(s_where)}
            """,
            tuple(s_params),
        ) as cur:
            kpis["sanciones"] = (await cur.fetchone())["sanciones"]

        f_where = [_visibility_sql(auth, "f", "COALESCE(l.desc_sector_generico, '')")]
        f_params: list[Any] = []
        if fecha_desde:
            f_where.append("f.fecha >= ?")
            f_params.append(fecha_desde)
        if fecha_hasta:
            f_where.append("f.fecha <= ?")
            f_params.append(fecha_hasta)
        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT COUNT(*) fichadas, COUNT(DISTINCT f.legajo) legajos_con_fichada
            FROM fichadas_consolidadas f
            LEFT JOIN latest_legajero l ON l.legajo = f.legajo
            WHERE {' AND '.join(f_where)}
            """,
            tuple(f_params),
        ) as cur:
            kpis.update(dict(await cur.fetchone()))

        filter_vis = _visibility_sql(auth, "l", "l.desc_sector_generico")
        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT DISTINCT desc_sector_generico value
            FROM latest_legajero l
            WHERE {filter_vis} AND TRIM(COALESCE(desc_sector_generico,'')) <> ''
            ORDER BY value
            """,
            (),
        ) as cur:
            sectores = [row["value"] for row in await cur.fetchall()]
        cargo_where = [filter_vis, "TRIM(COALESCE(l.desc_funcion,'')) <> ''"]
        cargo_params: list[Any] = []
        _append_multi_filter(cargo_where, cargo_params, "l.desc_sector_generico", sectores_sel)
        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT DISTINCT desc_funcion value
            FROM latest_legajero l
            WHERE {" AND ".join(cargo_where)}
            ORDER BY value
            """,
            tuple(cargo_params),
        ) as cur:
            cargos = [row["value"] for row in await cur.fetchall()]
        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT DISTINCT desc_grupo_personal value
            FROM latest_legajero l
            WHERE {filter_vis} AND TRIM(COALESCE(desc_grupo_personal,'')) <> ''
            ORDER BY value
            """,
            (),
        ) as cur:
            grupos = [row["value"] for row in await cur.fetchall()]
        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT DISTINCT TRIM(a.motivo) value
            FROM actividad_consolidada a
            WHERE {_visibility_sql(auth, "a", "a.sector")}
              AND COALESCE(a.ausentismo_contabiliza,0) = 1
              AND TRIM(COALESCE(a.motivo,'')) <> ''
            ORDER BY value
            """,
            (),
        ) as cur:
            motivos_filter = [row["value"] for row in await cur.fetchall()]

    return {
        "restricted": not _can_see_all(auth),
        "kpis": kpis,
        "data_range": data_range,
        "filters": {
            "sectores": sectores,
            "cargos": cargos,
            "grupos": grupos,
            "motivos": motivos_filter,
        },
        "series": {
            "diario": diario,
            "por_sector": por_sector,
            "por_sector_cargo": por_sector_cargo,
            "motivos": motivos,
            "sanciones": sanciones,
            "ranking": ranking,
        },
    }


@control_presencia_router.get("/filtros")
async def get_presencias_filtros(request: Request):
    auth = await _require_auth(request)
    op_window = _rrhh_operational_window()
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await _ensure_consolidated_temp(db, actividad=False, sanciones=False, fichadas=False)
        filter_vis = _visibility_sql(auth, "l", "l.desc_sector_generico")
        async with db.execute(
            f"""
            SELECT DISTINCT l.desc_sector_generico value
            FROM latest_legajero l
            JOIN rrhh_personas persona_activa
              ON persona_activa.legajo = l.legajo AND persona_activa.active = 1
            WHERE {filter_vis}
              AND TRIM(COALESCE(l.fecha_baja, '')) = ''
              AND TRIM(COALESCE(l.desc_sector_generico, '')) <> ''
            ORDER BY value
            """,
            (),
        ) as cur:
            sectores = [row["value"] for row in await cur.fetchall()]
        async with db.execute(
            f"""
            SELECT DISTINCT COALESCE(NULLIF(TRIM(l.desc_funcion), ''), NULLIF(TRIM(l.desc_posicion), '')) value
            FROM latest_legajero l
            JOIN rrhh_personas persona_activa
              ON persona_activa.legajo = l.legajo AND persona_activa.active = 1
            WHERE {filter_vis}
              AND TRIM(COALESCE(l.fecha_baja, '')) = ''
              AND TRIM(COALESCE(l.legajo, '')) <> ''
              AND COALESCE(NULLIF(TRIM(l.desc_funcion), ''), NULLIF(TRIM(l.desc_posicion), '')) IS NOT NULL
            ORDER BY value
            """,
            (),
        ) as cur:
            funciones = [row["value"] for row in await cur.fetchall()]
        async with db.execute(
            f"""
            SELECT l.desc_sector_generico sector,
                   COALESCE(NULLIF(TRIM(l.desc_funcion), ''), NULLIF(TRIM(l.desc_posicion), '')) funcion
            FROM latest_legajero l
            JOIN rrhh_personas persona_activa
              ON persona_activa.legajo = l.legajo AND persona_activa.active = 1
            WHERE {filter_vis}
              AND TRIM(COALESCE(l.fecha_baja, '')) = ''
              AND TRIM(COALESCE(l.legajo, '')) <> ''
              AND TRIM(COALESCE(l.desc_sector_generico, '')) <> ''
              AND COALESCE(NULLIF(TRIM(l.desc_funcion), ''), NULLIF(TRIM(l.desc_posicion), '')) IS NOT NULL
            GROUP BY l.desc_sector_generico, COALESCE(NULLIF(TRIM(l.desc_funcion), ''), NULLIF(TRIM(l.desc_posicion), ''))
            ORDER BY l.desc_sector_generico, funcion
            """,
            (),
        ) as cur:
            sector_funciones: dict[str, list[str]] = {}
            for row in await cur.fetchall():
                sector_name = row["sector"]
                funcion_name = row["funcion"]
                if sector_name and funcion_name:
                    sector_funciones.setdefault(sector_name, []).append(funcion_name)
        async with db.execute(
            f"""
            SELECT DISTINCT COALESCE(NULLIF(TRIM(l.desc_grupo_personal), ''), 'Sin grupo') value
            FROM latest_legajero l
            JOIN rrhh_personas persona_activa ON persona_activa.legajo = l.legajo AND persona_activa.active = 1
            WHERE {filter_vis} AND TRIM(COALESCE(l.fecha_baja, '')) = ''
            ORDER BY value
            """,
            (),
        ) as cur:
            grupos = [row["value"] for row in await cur.fetchall()]
    return {
        "fecha": op_window["fecha"],
        "jornada_inicio": op_window["inicio"],
        "jornada_fin": op_window["fin"],
        "jornada_key": op_window["jornada_key"],
        "jornada_descripcion": op_window["jornada_descripcion"],
        "jornada_source": op_window["jornada_source"],
        "jornada_mixta": op_window["jornada_mixta"],
        "jornada_margen_ingreso_minutos": op_window["jornada_margen_ingreso_minutos"],
        "consultado_en": op_window["now"].strftime("%Y-%m-%d %H:%M:%S"),
        "restricted": not _can_see_all(auth),
        "filters": {"sectores": sectores, "funciones": funciones, "sector_funciones": sector_funciones, "grupos": grupos},
    }


@router.get("/presencias")
async def get_presencias(
    request: Request,
    sector: str = "ALL",
    cargo: str = "ALL",
    persona: str = "",
):
    auth = await _require_auth(request)
    sectores_sel = _multi_query_values(request, "sector", sector)
    funciones_sel = _multi_query_values(request, "cargo", cargo)

    where = [_visibility_sql(auth, "l", "l.desc_sector_generico")]
    params: list[Any] = []
    _append_multi_filter(where, params, "l.desc_sector_generico", sectores_sel)
    _append_multi_filter(where, params, "COALESCE(NULLIF(TRIM(l.desc_funcion), ''), NULLIF(TRIM(l.desc_posicion), ''), 'Sin funcion')", funciones_sel)
    _append_persona_filter(where, params, persona, record_alias="l", legajero_alias="l", name_columns=("l.nombre",))

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await _ensure_consolidated_temp(db, actividad=False, sanciones=False, fichadas=False)
        async with db.execute(
            f"""
            {_with_consolidated()}
            SELECT l.legajo,
                   l.nombre,
                   COALESCE(NULLIF(TRIM(l.desc_sector_generico), ''), 'Sin sector') sector,
                   COALESCE(NULLIF(TRIM(l.desc_funcion), ''), NULLIF(TRIM(l.desc_posicion), ''), 'Sin funcion') funcion,
                   COALESCE(NULLIF(TRIM(l.desc_unidad_organizativa), ''), '') unidad,
                   COALESCE(NULLIF(TRIM(l.fecha_baja), ''), '') fecha_baja
            FROM latest_legajero l
            JOIN rrhh_personas persona_activa
              ON persona_activa.legajo = l.legajo AND persona_activa.active = 1
            WHERE {" AND ".join(where)}
              AND TRIM(COALESCE(l.fecha_baja, '')) = ''
              AND TRIM(COALESCE(l.legajo, '')) <> ''
            ORDER BY sector, funcion, l.nombre
            """,
            tuple(params),
        ) as cur:
            legajero = [dict(row) for row in await cur.fetchall()]

    resolved_sectors = sorted({
        _norm(row.get("sector"))
        for row in legajero
        if _norm(row.get("sector")) and _norm(row.get("sector")) != "Sin sector"
    })
    op_window = _rrhh_operational_window(sectores=resolved_sectors)
    fecha_iso = op_window["fecha"]
    legajos = [_norm_legajo(row.get("legajo")) for row in legajero]
    oracle_rows: list[dict[str, Any]] = []
    chunk_size = 850
    window_start = datetime.strptime(op_window["inicio"], "%Y-%m-%d %H:%M:%S")
    window_end = datetime.strptime(op_window["fin"], "%Y-%m-%d %H:%M:%S")
    entry_margin = int(op_window.get("jornada_margen_ingreso_minutos") or 0)
    entry_cutoff = window_start - timedelta(minutes=entry_margin) if entry_margin > 0 else None
    oracle_dates = _dates_between(window_start, window_end)
    try:
        for oracle_date in oracle_dates:
            for start in range(0, len(legajos), chunk_size):
                chunk = legajos[start:start + chunk_size]
                oracle_rows.extend(await asyncio.to_thread(_query_rrhh_presencias_jdbc, oracle_date, chunk))
    except RuntimeError as exc:
        logger.warning("No se pudo consultar presencias RRHH Oracle: %s", exc)
        raise HTTPException(status_code=500, detail=f"No se pudo consultar Oracle para presencias: {exc}") from exc

    oracle_by_legajo: dict[str, list[dict[str, Any]]] = {}
    for row in oracle_rows:
        oracle_by_legajo.setdefault(_norm_legajo(row.get("LEGAJO_NORM")), []).append(row)
    now_dt = op_window["now"]
    detail: list[dict[str, Any]] = []
    for row in legajero:
        legajo_norm = _norm_legajo(row.get("legajo"))
        oracle_row = _select_oracle_presence_row(
            oracle_by_legajo.get(legajo_norm, []),
            fecha_iso=fecha_iso,
            window_start=window_start,
            window_end=window_end,
            entry_cutoff=entry_cutoff,
        )
        status = _presence_status(
            oracle_row,
            fecha_iso,
            now_dt,
            window_start=window_start,
            window_end=window_end,
        )
        detail.append(
            {
                "legajo": row.get("legajo"),
                "legajo_norm": legajo_norm,
                "nombre": row.get("nombre"),
                "sector": row.get("sector"),
                "funcion": row.get("funcion"),
                "unidad": row.get("unidad"),
                "estado": status["estado"],
                "estado_label": status["estado_label"],
                "disponible": status["disponible"],
                "entrada_real": (oracle_row or {}).get("ENTRADA_REAL") or (oracle_row or {}).get("ENTRADAR") or "",
                "salida_real": (oracle_row or {}).get("SALIDA_REAL") or (oracle_row or {}).get("SALIDAR") or "",
                "hs_trabajadas": _presence_display_hours(
                    oracle_row,
                    fecha_iso,
                    window_start=window_start,
                    window_end=window_end,
                ),
                "hs_trabajadas_oracle": (oracle_row or {}).get("HS_TRABAJADAS") or "",
                "clase_ausentismo": (oracle_row or {}).get("CLASE_AUSENTISMO") or "",
                "descripcion_aus": (oracle_row or {}).get("DESCRIPCION_AUS") or "",
                "desc_unorg_oracle": (oracle_row or {}).get("DESC_UNORG") or "",
                "funcion_oracle": (oracle_row or {}).get("DESC_FUNCION") or "",
                "registros_oracle": (oracle_row or {}).get("REGISTROS") or 0,
            }
        )

    totals = _rollup_presencias(detail, "__all__")
    total = totals[0] if totals else {
        "dotacion": 0,
        "presentes_hoy": 0,
        "disponibles": 0,
        "presentes_no_disponibles": 0,
        "ausentes": 0,
        "vacaciones": 0,
        "francos": 0,
        "home_office": 0,
        "sin_registro": 0,
        "sin_fichada": 0,
    }
    sectores = _rollup_presencias(detail, "sector")
    funciones = _rollup_presencias(detail, "funcion")
    estados = _rollup_presencias(detail, "estado_label")
    return {
        "fecha": fecha_iso,
        "jornada_inicio": op_window["inicio"],
        "jornada_fin": op_window["fin"],
        "jornada_key": op_window["jornada_key"],
        "jornada_descripcion": op_window["jornada_descripcion"],
        "jornada_source": op_window["jornada_source"],
        "jornada_mixta": op_window["jornada_mixta"],
        "jornada_sectores": op_window["jornada_sectores"],
        "jornada_margen_ingreso_minutos": op_window["jornada_margen_ingreso_minutos"],
        "sectores_consultados": resolved_sectors,
        "fechas_oracle": oracle_dates,
        "consultado_en": now_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "restricted": not _can_see_all(auth),
        "totals": total,
        "sectores": sectores,
        "funciones": funciones,
        "estados": estados,
        "rows": detail,
    }


async def _rrhh_oracle_legajero_scope(request: Request, auth: dict[str, Any], sector: str, cargo: str, grupo: str, persona: str) -> list[dict[str, Any]]:
    where = [_visibility_sql(auth, "l", "l.desc_sector_generico")]
    args: list[Any] = []
    _append_multi_filter(where, args, "l.desc_sector_generico", _multi_query_values(request, "sector", sector))
    _append_multi_filter(where, args, "COALESCE(NULLIF(TRIM(l.desc_funcion), ''), NULLIF(TRIM(l.desc_posicion), ''), 'Sin funcion')", _multi_query_values(request, "cargo", cargo))
    _append_multi_filter(where, args, "COALESCE(NULLIF(TRIM(l.desc_grupo_personal), ''), 'Sin grupo')", _multi_query_values(request, "grupo", grupo))
    _append_persona_filter(where, args, persona, record_alias="l", legajero_alias="l", name_columns=("l.nombre",))
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await _ensure_consolidated_temp(db, actividad=False, sanciones=False, fichadas=False)
        async with db.execute(f"""
            SELECT l.legajo, l.nombre,
                   COALESCE(NULLIF(TRIM(l.desc_sector_generico), ''), 'Sin sector') sector,
                   COALESCE(NULLIF(TRIM(l.desc_funcion), ''), NULLIF(TRIM(l.desc_posicion), ''), 'Sin funcion') funcion,
                   COALESCE(NULLIF(TRIM(l.desc_grupo_personal), ''), 'Sin grupo') grupo
            FROM latest_legajero l
            JOIN rrhh_personas p ON p.legajo=l.legajo AND p.active=1
            WHERE {' AND '.join(where)} AND TRIM(COALESCE(l.fecha_baja, ''))='' AND TRIM(COALESCE(l.legajo, ''))<>''
            ORDER BY l.nombre COLLATE NOCASE, l.legajo
        """, args) as cur:
            return [dict(row) for row in await cur.fetchall()]


async def _rrhh_oracle_presence_range(legajos: list[str], start: datetime, end: datetime) -> list[dict[str, Any]]:
    if (end.date() - start.date()).days > 31:
        raise HTTPException(status_code=400, detail="El rango máximo de consulta es de 32 días.")
    dates = _dates_between(start - timedelta(days=1), end + timedelta(days=1))
    rows: list[dict[str, Any]] = []
    try:
        for oracle_date in dates:
            for index in range(0, len(legajos), 850):
                rows.extend(await asyncio.to_thread(_query_rrhh_presencias_jdbc, oracle_date, legajos[index:index + 850]))
    except RuntimeError as exc:
        logger.warning("No se pudo consultar Oracle para ausencias/jornadas: %s", exc)
        raise HTTPException(status_code=500, detail=f"No se pudo consultar Oracle: {exc}") from exc
    return rows


def _rrhh_presence_interval(row: dict[str, Any]) -> tuple[datetime | None, datetime | None]:
    raw_date = _norm(row.get("FECHA"))
    row_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}" if re.fullmatch(r"\d{8}", raw_date) else ""
    return _presence_entry_exit(row, row_date or date.today().isoformat())


def _rrhh_planned_schedule(records: list[dict[str, Any]], query_end: datetime) -> dict[str, Any]:
    """Obtiene el plan horario del registro más cercano y detecta un inicio aún futuro."""
    candidates: list[tuple[datetime | None, str, str]] = []
    for record in records:
        plan = _norm(record.get("PLAN_HORARIO"))
        raw_date = _norm(record.get("FECHA"))
        start_text = _oracle_theoretical_start(record)
        planned_start = None
        if re.fullmatch(r"\d{8}", raw_date) and start_text:
            try:
                planned_start = datetime.combine(
                    date(int(raw_date[:4]), int(raw_date[4:6]), int(raw_date[6:8])),
                    time.fromisoformat(start_text),
                )
            except ValueError:
                pass
        if plan or planned_start:
            candidates.append((planned_start, plan, start_text[:5] if start_text else ""))
    if not candidates:
        return {"plan_horario": "", "inicio_planificado": None, "turno_no_iniciado": False}
    future = sorted((item for item in candidates if item[0] and item[0] > query_end), key=lambda item: item[0])
    chosen = future[0] if future else min(candidates, key=lambda item: abs(((item[0] or query_end) - query_end).total_seconds()))
    return {
        "plan_horario": chosen[1],
        "inicio_planificado": chosen[0],
        "turno_no_iniciado": bool(chosen[0] and chosen[0] > query_end),
    }


def _rrhh_turno_for_schedule(start: datetime | None) -> str:
    if not start:
        return "SIN_TURNO"
    if 6 <= start.hour < 14:
        return "MAÑANA"
    if 14 <= start.hour < 22:
        return "TARDE"
    return "NOCHE"


def _rrhh_has_out_of_schedule_entry(records: list[dict[str, Any]]) -> bool:
    """Detecta ingresos a más de una hora del inicio previsto informado por Oracle."""
    for record in records:
        entry, _ = _rrhh_presence_interval(record)
        raw_date = _norm(record.get("FECHA"))
        start_text = _oracle_theoretical_start(record)
        if not entry or not re.fullmatch(r"\d{8}", raw_date) or not start_text:
            continue
        try:
            planned = datetime.combine(
                date(int(raw_date[:4]), int(raw_date[4:6]), int(raw_date[6:8])),
                time.fromisoformat(start_text),
            )
        except ValueError:
            continue
        if abs((entry - planned).total_seconds()) > 60 * 60:
            return True
    return False


async def init_ausencias_gestion_db() -> None:
    """Inicializa la base aislada de gestión manual de ausentismo."""
    AUSENCIAS_GESTION_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(AUSENCIAS_GESTION_DB_PATH) as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS ausencias_gestion (
            legajo TEXT NOT NULL, fecha DATE NOT NULL, turno TEXT NOT NULL DEFAULT 'SIN_TURNO',
            estado TEXT NOT NULL DEFAULT 'PENDIENTE', tipo_ausencia TEXT NOT NULL DEFAULT '', motivo TEXT NOT NULL DEFAULT '',
            fecha_retorno DATE, proxima_citacion DATE, observacion TEXT NOT NULL DEFAULT '', es_prolongada INTEGER NOT NULL DEFAULT 0,
            updated_by TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (legajo, fecha, turno))""")
        await db.execute("""CREATE TABLE IF NOT EXISTS ausencias_gestion_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, legajo TEXT NOT NULL, fecha DATE NOT NULL, turno TEXT NOT NULL,
            anterior_json TEXT, nuevo_json TEXT NOT NULL, usuario TEXT NOT NULL, fecha_actualizacion TEXT NOT NULL)""")
        await db.execute("""CREATE INDEX IF NOT EXISTS idx_ausencias_gestion_audit_caso
            ON ausencias_gestion_audit(legajo, fecha, turno, id)""")
        await db.execute("""CREATE TABLE IF NOT EXISTS jornadas_extensas_comentarios (
            legajo TEXT NOT NULL, fecha DATE NOT NULL, comentario TEXT NOT NULL DEFAULT '',
            updated_by TEXT NOT NULL, updated_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (legajo, fecha))""")
        await db.execute("""CREATE TABLE IF NOT EXISTS jornadas_extensas_comentarios_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, legajo TEXT NOT NULL, fecha DATE NOT NULL,
            anterior_json TEXT, nuevo_json TEXT NOT NULL, usuario TEXT NOT NULL, fecha_actualizacion TEXT NOT NULL)""")
        await db.execute("""CREATE TABLE IF NOT EXISTS ausentismo_codigos_sap (
            codigo TEXT PRIMARY KEY, motivo TEXT NOT NULL DEFAULT '', sap TEXT NOT NULL DEFAULT '', ssff TEXT NOT NULL DEFAULT '',
            dc TEXT NOT NULL DEFAULT '', fc TEXT NOT NULL DEFAULT '', observacion TEXT NOT NULL DEFAULT '',
            source_file TEXT NOT NULL, updated_by TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        await db.execute("""CREATE TABLE IF NOT EXISTS ausentismo_legajo_codigos (
            legajo TEXT PRIMARY KEY, codigo TEXT NOT NULL, nombre TEXT NOT NULL DEFAULT '', unidad TEXT NOT NULL DEFAULT '',
            sector TEXT NOT NULL DEFAULT '', funcion TEXT NOT NULL DEFAULT '', area_personal TEXT NOT NULL DEFAULT '',
            source_file TEXT NOT NULL, updated_by TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        await db.execute("""CREATE TABLE IF NOT EXISTS ausentismo_importaciones (
            id INTEGER PRIMARY KEY AUTOINCREMENT, tipo TEXT NOT NULL, archivo TEXT NOT NULL, filas INTEGER NOT NULL,
            usuario TEXT NOT NULL, fecha_importacion TEXT NOT NULL)""")
        await db.commit()


def _uploaded_ausentismo_rows(path: Path) -> tuple[str, list[dict[str, Any]]]:
    rows = _read_workbook_rows(path)
    if not rows:
        raise HTTPException(400, "La planilla no contiene filas.")
    headers = _unique_headers(rows[0])
    if "codigo" not in headers:
        raise HTTPException(400, "La planilla debe incluir la columna CODIGO.")
    result: list[dict[str, Any]] = []
    for row in rows[1:]:
        if not any(value not in (None, "") for value in row):
            continue
        result.append({headers[index]: row[index] if index < len(row) else None for index in range(len(headers))})
    if "legajo" in headers:
        return "legajos", result
    if "motivo" in headers:
        return "catalogo", result
    raise HTTPException(400, "No se reconoció la estructura. Use el catálogo SAP o la planilla de códigos por legajo.")


async def _ausentismo_config_summary() -> dict[str, Any]:
    async with aiosqlite.connect(AUSENCIAS_GESTION_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT COUNT(*) cantidad, MAX(updated_at) actualizado_en FROM ausentismo_codigos_sap") as cur:
            catalogo = dict(await cur.fetchone())
        async with db.execute("SELECT COUNT(*) cantidad, MAX(updated_at) actualizado_en FROM ausentismo_legajo_codigos") as cur:
            legajos = dict(await cur.fetchone())
        async with db.execute("SELECT tipo, archivo, filas, usuario, fecha_importacion FROM ausentismo_importaciones ORDER BY id DESC LIMIT 5") as cur:
            imports = [dict(row) for row in await cur.fetchall()]
    return {"catalogo": catalogo, "legajos": legajos, "programadas": len(PROGRAMMED_ABSENCE_CODES), "importaciones": imports}


@control_presencia_router.get("/configuracion-ausentismo")
async def get_configuracion_ausentismo(request: Request):
    auth = await _require_auth(request)
    _require_rrhh_write_role(auth)
    return await _ausentismo_config_summary()


@control_presencia_router.post("/configuracion-ausentismo/importar")
async def importar_configuracion_ausentismo(request: Request, archivo: UploadFile = File(...)):
    auth = await _require_auth(request)
    _require_rrhh_write_role(auth)
    suffix = Path(archivo.filename or "").suffix.lower()
    if suffix not in {".xlsx", ".xls"}:
        raise HTTPException(400, "Seleccione un archivo Excel (.xlsx o .xls).")
    content = await archivo.read()
    if not content or len(content) > 20 * 1024 * 1024:
        raise HTTPException(400, "El archivo está vacío o supera 20 MB.")
    with tempfile.TemporaryDirectory() as temp_dir:
        path = Path(temp_dir) / f"importacion{suffix}"
        path.write_bytes(content)
        kind, rows = _uploaded_ausentismo_rows(path)
    if not rows:
        raise HTTPException(400, "La planilla no tiene registros para importar.")
    now, user, filename = _now(), auth.get("username") or "", Path(archivo.filename or "planilla.xlsx").name
    async with aiosqlite.connect(AUSENCIAS_GESTION_DB_PATH, timeout=30) as db:
        await db.execute("BEGIN IMMEDIATE")
        if kind == "catalogo":
            await db.execute("DELETE FROM ausentismo_codigos_sap")
            values = []
            for row in rows:
                code = _norm_codigo(row.get("codigo"))
                if code:
                    values.append((code, _norm(row.get("motivo")), _norm(row.get("sap")), _norm(row.get("ssff")), _norm(row.get("dc")), _norm(row.get("fc")), _norm(row.get("just_no_just")), filename, user, now))
            await db.executemany("""INSERT INTO ausentismo_codigos_sap (codigo,motivo,sap,ssff,dc,fc,observacion,source_file,updated_by,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)""", values)
        else:
            await db.execute("DELETE FROM ausentismo_legajo_codigos")
            values = []
            for row in rows:
                legajo, code = _norm_legajo(row.get("legajo")), _norm_codigo(row.get("codigo"))
                if legajo and code:
                    values.append((legajo, code, _norm(row.get("nombre_del_empleado_o_candidato")), _norm(row.get("desc_unid_organiz")), _norm(row.get("descrip_sector_generico")), _norm(row.get("desc_funcion")), _norm(row.get("area_de_personal")), filename, user, now))
            await db.executemany("""INSERT INTO ausentismo_legajo_codigos (legajo,codigo,nombre,unidad,sector,funcion,area_personal,source_file,updated_by,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)""", values)
        await db.execute("INSERT INTO ausentismo_importaciones (tipo,archivo,filas,usuario,fecha_importacion) VALUES (?,?,?,?,?)", (kind, filename, len(values), user, now))
        await db.commit()
    return {"ok": True, "tipo": kind, "filas": len(values), "configuracion": await _ausentismo_config_summary()}


async def _rrhh_ausencias_gestion_map(keys: list[tuple[str, str, str]]) -> dict[tuple[str, str, str], dict[str, Any]]:
    if not keys:
        return {}
    where = " OR ".join("(legajo=? AND fecha=? AND turno=?)" for _ in keys)
    params = [value for key in keys for value in key]
    async with aiosqlite.connect(AUSENCIAS_GESTION_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(f"SELECT * FROM ausencias_gestion WHERE {where}", params) as cur:
            return {(row["legajo"], row["fecha"], row["turno"]): dict(row) for row in await cur.fetchall()}


async def _ausentismo_legajo_codes(legajos: list[str]) -> dict[str, str]:
    if not legajos:
        return {}
    placeholders = ",".join("?" for _ in legajos)
    async with aiosqlite.connect(AUSENCIAS_GESTION_DB_PATH) as db:
        async with db.execute(f"SELECT legajo, codigo FROM ausentismo_legajo_codigos WHERE legajo IN ({placeholders})", legajos) as cur:
            return {_norm_legajo(row[0]): _norm_codigo(row[1]) for row in await cur.fetchall()}


def _ausentismo_semaforo(codigo: str) -> str:
    if codigo == "5":
        return "ROJO"
    if codigo in {"2", "3"}:
        return "AMARILLO"
    return "VERDE"


class AusenciaGestionRequest(BaseModel):
    legajo: str
    fecha: date
    turno: str = "SIN_TURNO"
    estado: str = "PENDIENTE"
    tipo_ausencia: str = ""
    motivo: str = ""
    fecha_retorno: date | None = None
    proxima_citacion: date | None = None
    observacion: str = ""
    es_prolongada: bool = False
    version: int = 0


class JornadaComentarioRequest(BaseModel):
    legajo: str
    fecha: date
    comentario: str = ""
    version: int = 0


async def _jornadas_comentarios_map(keys: list[tuple[str, str]]) -> dict[tuple[str, str], dict[str, Any]]:
    if not keys:
        return {}
    where = " OR ".join("(legajo=? AND fecha=?)" for _ in keys)
    params = [value for key in keys for value in key]
    async with aiosqlite.connect(AUSENCIAS_GESTION_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(f"SELECT * FROM jornadas_extensas_comentarios WHERE {where}", params) as cur:
            return {(row["legajo"], row["fecha"]): dict(row) for row in await cur.fetchall()}


@control_presencia_router.post("/jornadas-extensas/comentario")
async def save_jornada_extensa_comentario(req: JornadaComentarioRequest, request: Request):
    auth = await _require_auth(request)
    _require_rrhh_write_role(auth)
    legajo, fecha, comentario = _norm_legajo(req.legajo), req.fecha.isoformat(), req.comentario.strip()
    if not legajo or len(comentario) > 2000:
        raise HTTPException(400, "Legajo o comentario inválido.")
    key, user, now = (legajo, fecha), auth.get("username") or "", _now()
    async with aiosqlite.connect(AUSENCIAS_GESTION_DB_PATH, timeout=30) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute("SELECT * FROM jornadas_extensas_comentarios WHERE legajo=? AND fecha=?", key) as cur:
            old = await cur.fetchone()
        if (old["version"] if old else 0) != req.version:
            raise HTTPException(409, "El comentario fue modificado por otro usuario. Actualizá la consulta.")
        new = {"comentario": comentario, "version": req.version + 1, "updated_by": user, "updated_at": now}
        await db.execute("""INSERT INTO jornadas_extensas_comentarios (legajo,fecha,comentario,updated_by,updated_at,version)
            VALUES (?,?,?,?,?,?) ON CONFLICT(legajo,fecha) DO UPDATE SET comentario=excluded.comentario,updated_by=excluded.updated_by,updated_at=excluded.updated_at,version=excluded.version""", (*key, comentario, user, now, new["version"]))
        await db.execute("INSERT INTO jornadas_extensas_comentarios_audit (legajo,fecha,anterior_json,nuevo_json,usuario,fecha_actualizacion) VALUES (?,?,?,?,?,?)", (*key, json.dumps(dict(old), ensure_ascii=False) if old else None, json.dumps(new, ensure_ascii=False), user, now))
        await db.commit()
    return {"ok": True, "comentario": new}


@control_presencia_router.post("/ausencias/gestion")
async def save_ausencia_gestion(req: AusenciaGestionRequest, request: Request):
    auth = await _require_auth(request)
    _require_rrhh_write_role(auth)
    legajo, turno = _norm_legajo(req.legajo), _norm(req.turno).upper() or "SIN_TURNO"
    estado = _norm(req.estado).upper() or "PENDIENTE"
    if not legajo or turno not in {"MAÑANA", "TARDE", "NOCHE", "SIN_TURNO"}:
        raise HTTPException(400, "Legajo o turno inválido.")
    if estado not in {"PENDIENTE", "VALIDADO", "AUSENCIA PREVISTA", "NO CONSIDERAR"}:
        raise HTTPException(400, "Estado de gestión inválido.")
    if any(len(value) > limit for value, limit in ((req.tipo_ausencia, 120), (req.motivo, 500), (req.observacion, 2000))):
        raise HTTPException(400, "Uno de los campos supera el largo permitido.")
    fecha, now, user = req.fecha.isoformat(), _now(), auth.get("username") or ""
    key = (legajo, fecha, turno)
    async with aiosqlite.connect(AUSENCIAS_GESTION_DB_PATH, timeout=30) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        async with db.execute("SELECT * FROM ausencias_gestion WHERE legajo=? AND fecha=? AND turno=?", key) as cur:
            old = await cur.fetchone()
        if (old["version"] if old else 0) != req.version:
            raise HTTPException(409, "La gestión fue modificada por otro usuario. Actualizá la consulta.")
        values = {"estado": estado, "tipo_ausencia": req.tipo_ausencia.strip(), "motivo": req.motivo.strip(), "fecha_retorno": req.fecha_retorno.isoformat() if req.fecha_retorno else None, "proxima_citacion": req.proxima_citacion.isoformat() if req.proxima_citacion else None, "observacion": req.observacion.strip(), "es_prolongada": int(req.es_prolongada), "version": req.version + 1}
        await db.execute("""INSERT INTO ausencias_gestion (legajo,fecha,turno,estado,tipo_ausencia,motivo,fecha_retorno,proxima_citacion,observacion,es_prolongada,updated_by,updated_at,version)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(legajo,fecha,turno) DO UPDATE SET estado=excluded.estado,tipo_ausencia=excluded.tipo_ausencia,motivo=excluded.motivo,fecha_retorno=excluded.fecha_retorno,proxima_citacion=excluded.proxima_citacion,observacion=excluded.observacion,es_prolongada=excluded.es_prolongada,updated_by=excluded.updated_by,updated_at=excluded.updated_at,version=excluded.version""",
            (*key, values["estado"], values["tipo_ausencia"], values["motivo"], values["fecha_retorno"], values["proxima_citacion"], values["observacion"], values["es_prolongada"], user, now, values["version"]))
        await db.execute("INSERT INTO ausencias_gestion_audit (legajo,fecha,turno,anterior_json,nuevo_json,usuario,fecha_actualizacion) VALUES (?,?,?,?,?,?,?)", (*key, json.dumps(dict(old), ensure_ascii=False) if old else None, json.dumps(values, ensure_ascii=False), user, now))
        await db.commit()
    return {"ok": True, "gestion": {**values, "updated_by": user, "updated_at": now}}


@control_presencia_router.get("/ausencias/gestion/historial")
async def get_ausencia_gestion_historial(
    request: Request, legajo: str, fecha: date, turno: str = "SIN_TURNO",
    antes_de: int | None = Query(default=None, gt=0),
):
    auth = await _require_auth(request)
    _require_rrhh_write_role(auth)
    legajo, turno = _norm_legajo(legajo), _norm(turno).upper() or "SIN_TURNO"
    if not legajo or turno not in {"MAÑANA", "TARDE", "NOCHE", "SIN_TURNO"}:
        raise HTTPException(400, "Legajo o turno inválido.")

    page_size = 25
    params: list[Any] = [legajo, fecha.isoformat(), turno]
    cursor_clause = ""
    if antes_de is not None:
        cursor_clause = " AND id < ?"
        params.append(antes_de)
    params.append(page_size + 1)
    async with aiosqlite.connect(AUSENCIAS_GESTION_DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            f"""SELECT id, usuario, fecha_actualizacion, anterior_json, nuevo_json
                FROM ausencias_gestion_audit
                WHERE legajo=? AND fecha=? AND turno=?{cursor_clause}
                ORDER BY id DESC LIMIT ?""",
            params,
        ) as cur:
            rows = await cur.fetchall()
    return {
        "cambios": [
            {
                "usuario": row["usuario"],
                "fecha_actualizacion": row["fecha_actualizacion"],
                "anterior": json.loads(row["anterior_json"]) if row["anterior_json"] else None,
                "nuevo": json.loads(row["nuevo_json"]),
            }
            for row in rows[:page_size]
        ],
        "siguiente": rows[page_size - 1]["id"] if len(rows) > page_size else None,
    }


@control_presencia_router.get("/ausencias")
async def get_ausencias(request: Request, desde: str, hasta: str, sector: str = "ALL", cargo: str = "ALL", grupo: str = "ALL", persona: str = "", ingreso_teorico_desde: str = "", ingreso_teorico_hasta: str = ""):
    try:
        start, end = datetime.fromisoformat(desde), datetime.fromisoformat(hasta)
        if end <= start:
            raise ValueError()
    except ValueError:
        raise HTTPException(status_code=400, detail="Indique un rango de fecha y hora válido.")
    auth = await _require_auth(request)
    people = await _rrhh_oracle_legajero_scope(request, auth, sector, cargo, grupo, persona)
    manual_codes = await _ausentismo_legajo_codes([_norm_legajo(row["legajo"]) for row in people])
    raw = await _rrhh_oracle_presence_range([_norm_legajo(row["legajo"]) for row in people], start, end)
    now_local = datetime.now()
    consultado_en = datetime.now().astimezone().isoformat(timespec="seconds")
    scoped_legajos = {_norm_legajo(person["legajo"]) for person in people}
    by_legajo: dict[str, list[dict[str, Any]]] = {}
    for item in raw:
        legajo = _norm_legajo(item.get("LEGAJO_NORM"))
        if legajo in scoped_legajos:
            by_legajo.setdefault(legajo, []).append(item)
    # Oracle/SAP define el universo del intervalo. Las filas de margen solo se
    # conservan si su fichada o su ingreso teórico realmente cae en la ventana;
    # nunca deben generar un turno futuro o una ausencia por sí solas.
    eligible_by_legajo: dict[str, list[dict[str, Any]]] = {}
    sap_legajos: set[str] = set()
    with_schedule: set[str] = set()
    outside_schedule: set[str] = set()
    start_day, end_day = start.strftime("%Y%m%d"), end.strftime("%Y%m%d")
    for legajo, records in by_legajo.items():
        eligible = []
        for record in records:
            entry, exit_time = _rrhh_presence_interval(record)
            overlaps = (bool(entry and start <= entry <= end)
                        or bool(entry and entry <= end and (exit_time is None or exit_time >= start))
                        or bool(exit_time and start <= exit_time <= end))
            theoretical = _oracle_theoretical_start(record)
            raw_date = _norm(record.get("FECHA"))
            belongs_to_period = bool(re.fullmatch(r"\d{8}", raw_date) and start_day <= raw_date <= end_day)
            theoretical_dt = None
            if theoretical and re.fullmatch(r"\d{8}", raw_date):
                try:
                    theoretical_dt = datetime.combine(
                        date.fromisoformat(f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"),
                        time.fromisoformat(theoretical[:8]),
                    )
                except ValueError:
                    pass
            theoretical_in_range = theoretical_dt is not None and start <= theoretical_dt <= end
            if belongs_to_period or overlaps:
                sap_legajos.add(legajo)
                if theoretical_dt is not None:
                    with_schedule.add(legajo)
                    if belongs_to_period and not theoretical_in_range:
                        outside_schedule.add(legajo)
            if overlaps or theoretical_in_range:
                eligible.append(record)
        if eligible:
            eligible_by_legajo[legajo] = eligible
    people = [person for person in people if _norm_legajo(person.get("legajo")) in eligible_by_legajo]
    def _clock_minutes(value: str) -> int | None:
        match = re.match(r"^(\d{1,2}):(\d{2})", str(value or "").strip())
        if not match:
            return None
        hour, minute = int(match.group(1)), int(match.group(2))
        return hour * 60 + minute if 0 <= hour <= 23 and 0 <= minute <= 59 else None
    schedule_from, schedule_to = _clock_minutes(ingreso_teorico_desde), _clock_minutes(ingreso_teorico_hasta)
    if (ingreso_teorico_desde and schedule_from is None) or (ingreso_teorico_hasta and schedule_to is None):
        raise HTTPException(status_code=400, detail="El rango horario teórico no es válido. Use HH:MM.")
    if schedule_from is not None and schedule_to is not None and schedule_to < schedule_from:
        raise HTTPException(status_code=400, detail="La hora teórica hasta debe ser posterior o igual a desde.")
    if schedule_from is not None or schedule_to is not None:
        filtered_people = []
        for person in people:
            legajo_key = _norm_legajo(person["legajo"])
            records = eligible_by_legajo.get(legajo_key, [])
            matches = []
            for record in records:
                schedule = _oracle_activity_schedule(record)
                value = _clock_minutes(schedule.get("inicio") or "")
                if value is not None and (schedule_from is None or value >= schedule_from) and (schedule_to is None or value <= schedule_to):
                    matches.append(record)
            if matches:
                filtered_people.append(person)
                eligible_by_legajo[legajo_key] = matches
        people = filtered_people
    rows = []
    presentes_ahora: list[dict[str, Any]] = []
    indicadores = {"presentes": 0, "presentes_convocados": 0, "home_office": 0, "presentes_con_retraso": 0, "fuera_de_horario": 0, "sin_presencia_detectada": 0, "turnos_no_iniciados": 0, "ausencias_programadas": 0}
    for person_row in people:
        records = eligible_by_legajo.get(_norm_legajo(person_row["legajo"]), [])
        present = []
        for record in records:
            entry, exit_time = _rrhh_presence_interval(record)
            # Una fichada de ingreso dentro del rango alcanza para considerar
            # al legajo presente, aun cuando la salida venga vacía o con una
            # fecha inconsistente en Oracle.
            overlaps = (
                bool(entry and start <= entry <= end)
                or bool(entry and entry <= end and (exit_time is None or exit_time >= start))
                or bool(exit_time and start <= exit_time <= end)
            )
            if overlaps:
                present.append((entry, exit_time, record))
        if present:
            indicadores["presentes"] += 1
            indicadores["presentes_convocados"] += 1
            if any(_presence_hours(item.get("TARDANZAS")) > 0.5 for _, _, item in present):
                indicadores["presentes_con_retraso"] += 1
            if _rrhh_has_out_of_schedule_entry(records):
                indicadores["fuera_de_horario"] += 1
            # "Presentes al corte" representa personas presentes en este momento,
            # no fichadas cerradas de una consulta histórica. Una salida pasada
            # nunca debe seguir apareciendo como presente ahora.
            active = next(((entry, exit_time, item) for entry, exit_time, item in present
                           if entry and entry <= now_local and (exit_time is None or exit_time >= now_local)), None)
            selected = active or max(present, key=lambda item: item[0] or datetime.min)
            if selected:
                entry, exit_time, item = selected
                presentes_ahora.append({**person_row,
                    "estado": "PRESENTE AHORA" if active else "PRESENTE EN INTERVALO",
                    "entrada_real": entry.strftime("%Y-%m-%d %H:%M") if entry else "",
                    "salida_real": exit_time.strftime("%Y-%m-%d %H:%M") if exit_time else "",
                    "plan_horario": _norm(item.get("PLAN_HORARIO")),
                    "ingreso_teorico": _oracle_theoretical_start(item) or "No informado en Oracle"})
            continue
        reason = next((_norm(item.get("DESCRIPCION_AUS")) for item in records if _norm(item.get("DESCRIPCION_AUS"))), "")
        codigo = next((_norm(item.get("CLASE_AUSENTISMO")) for item in records if _norm(item.get("CLASE_AUSENTISMO"))), "")
        codigo_norm = _norm_codigo(codigo)
        if codigo_norm == HOME_OFFICE_CODE:
            indicadores["home_office"] += 1
            indicadores["presentes_convocados"] += 1
            # Home Office no tiene fichada física, pero debe quedar visible
            # en la grilla para explicar por qué no aparece como presente.
            reason = reason or "Home Office"
        if codigo_norm in PROGRAMMED_ABSENCE_CODES:
            indicadores["ausencias_programadas"] += 1
            continue
        kind = _presence_reason_kind(reason)
        timed = [(entry, exit_time) for entry, exit_time in (_rrhh_presence_interval(item) for item in records) if entry or exit_time]
        last_entry = max((entry for entry, _ in timed if entry), default=None)
        last_exit = max((exit_time for _, exit_time in timed if exit_time), default=None)
        schedule = _rrhh_planned_schedule(records, end)
        if re.search(r"\bLIBR\b", _norm(schedule["plan_horario"]).upper()):
            continue
        future_shift = schedule["turno_no_iniciado"]
        if future_shift:
            indicadores["turnos_no_iniciados"] += 1
        else:
            indicadores["sin_presencia_detectada"] += 1
        status = "TURNO AÚN NO INICIADO" if future_shift else ("ERROR: SIN REGISTRO" if not records else ("AUSENCIA INFORMADA" if reason else "NO PRESENTE"))
        comment = (f"Inicio planificado: {schedule['inicio_planificado'].strftime('%Y-%m-%d %H:%M')}" if future_shift else "")
        fecha_gestion = (schedule["inicio_planificado"] or end).date().isoformat()
        turno_gestion = _rrhh_turno_for_schedule(schedule["inicio_planificado"])
        manual_code = manual_codes.get(_norm_legajo(person_row["legajo"]), "")
        theoretical_start = next((_oracle_theoretical_start(item) for item in records if _oracle_theoretical_start(item)), "")
        rows.append({**person_row, "fecha_gestion": fecha_gestion, "turno_gestion": turno_gestion, "codigo": codigo, "codigo_personal": manual_code, "semaforo": _ausentismo_semaforo(manual_code), "estado": status, "comentario": comment, "plan_horario": schedule["plan_horario"], "ingreso_teorico": theoretical_start[:5] if theoretical_start else "No informado en Oracle",
                     "inicio_planificado": schedule["inicio_planificado"].strftime("%Y-%m-%d %H:%M") if schedule["inicio_planificado"] else "",
                     "tipo_ausencia": "turno_no_iniciado" if future_shift else (kind or "sin_presencia"), "motivo": reason,
                     "ultima_entrada": last_entry.strftime("%Y-%m-%d %H:%M") if last_entry else "",
                     "ultima_salida": last_exit.strftime("%Y-%m-%d %H:%M") if last_exit else ""})
    managed = await _rrhh_ausencias_gestion_map([(row["legajo"], row["fecha_gestion"], row["turno_gestion"]) for row in rows])
    for row in rows:
        row["gestion"] = managed.get((row["legajo"], row["fecha_gestion"], row["turno_gestion"]), {"estado": "PENDIENTE", "tipo_ausencia": "", "motivo": "", "fecha_retorno": None, "proxima_citacion": None, "observacion": "", "es_prolongada": 0, "version": 0})
    indicadores["pct_sin_presencia_sobre_presentes"] = round(indicadores["sin_presencia_detectada"] * 100 / indicadores["presentes"], 1) if indicadores["presentes"] else 0
    return {
        "desde": start.isoformat(timespec="minutes"),
        "hasta": end.isoformat(timespec="minutes"),
        "consultado_en": consultado_en,
        "puede_gestionar_ausencias": auth.get("role") in FULL_ACCESS_ROLES,
        "universo": len(people),
        "alcance_sap": {
            "legajos": len(sap_legajos),
            "fuera_de_rango": len(outside_schedule.difference(eligible_by_legajo)),
            "sin_horario_teorico": len(sap_legajos - with_schedule),
        },
        "indicadores": indicadores,
        "presentes_ahora": presentes_ahora,
        "rows": rows,
    }


@control_presencia_router.get("/jornadas-extensas")
async def get_jornadas_extensas(request: Request, fecha_desde: str, fecha_hasta: str, sector: str = "ALL", cargo: str = "ALL", grupo: str = "ALL", persona: str = ""):
    try:
        start, end = datetime.combine(date.fromisoformat(fecha_desde), time.min), datetime.combine(date.fromisoformat(fecha_hasta), time.max)
        if end < start:
            raise ValueError()
    except ValueError:
        raise HTTPException(status_code=400, detail="Indique un rango de fechas válido.")
    auth = await _require_auth(request)
    people = await _rrhh_oracle_legajero_scope(request, auth, sector, cargo, grupo, persona)
    people_by_legajo = {_norm_legajo(item["legajo"]): item for item in people}
    raw = await _rrhh_oracle_presence_range(list(people_by_legajo), start, end)
    consultado_en = datetime.now().astimezone().isoformat(timespec="seconds")
    rows = []
    for item in raw:
        raw_date = _norm(item.get("FECHA"))
        if not re.fullmatch(r"\d{8}", raw_date):
            continue
        item_date = date(int(raw_date[:4]), int(raw_date[4:6]), int(raw_date[6:8]))
        hours = _presence_hours(item.get("HS_TRABAJADAS"))
        legajo = _norm_legajo(item.get("LEGAJO_NORM"))
        if start.date() <= item_date <= end.date() and hours > 15 and legajo in people_by_legajo:
            entry, exit_time = _rrhh_presence_interval(item)
            rows.append({**people_by_legajo[legajo], "fecha": item_date.isoformat(), "hs_trabajadas": round(hours, 2),
                         "entrada": entry.strftime("%Y-%m-%d %H:%M") if entry else "", "salida": exit_time.strftime("%Y-%m-%d %H:%M") if exit_time else ""})
    rows.sort(key=lambda item: (-item["hs_trabajadas"], item["fecha"], item["nombre"].casefold()))
    comments = await _jornadas_comentarios_map([(row["legajo"], row["fecha"]) for row in rows])
    for row in rows:
        row["comentario_gestion"] = comments.get((row["legajo"], row["fecha"]), {"comentario": "", "version": 0})
    return {"fecha_desde": fecha_desde, "fecha_hasta": fecha_hasta, "consultado_en": consultado_en, "umbral_horas": 15, "universo": len(people), "rows": rows}


async def _query_rows(sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await _ensure_consolidated_temp(
            db,
            actividad="actividad_consolidada" in sql,
            sanciones="sanciones_consolidadas" in sql,
            fichadas="fichadas_consolidadas" in sql,
        )
        async with db.execute(sql, params) as cur:
            return [dict(row) for row in await cur.fetchall()]


def _franco_delta(row: dict[str, Any], rules: list[dict[str, Any]]) -> tuple[float, str, str]:
    haystack = " ".join(
        _norm(row.get(key)).upper()
        for key in ("motivo", "horario", "horario_teorico", "aus_pres_codigo", "ausentismo_clasificacion")
    )
    if _to_float(row.get("hs_100")) > 0 and any(token in haystack for token in ("FRANCO", "DESCANSO", "LIBRE")):
        haystack = f"{haystack} HS 100"
    for rule in rules:
        pattern = _norm(rule.get("patron")).upper()
        if pattern and pattern in haystack:
            delta = _to_float(rule.get("delta"))
            return delta, pattern, "credito" if delta > 0 else "debito" if delta < 0 else "neutro"
    return 0.0, "", ""


@router.get("/francos")
async def get_francos(
    request: Request,
    fecha_desde: str | None = None,
    fecha_hasta: str | None = None,
    persona: str = "",
    sector: str = "ALL",
    cargo: str = "ALL",
    grupo: str = "ALL",
    limit: int = Query(500, ge=1, le=2000),
):
    auth = await _require_auth(request)
    sectores_sel = _multi_query_values(request, "sector", sector)
    cargos_sel = _multi_query_values(request, "cargo", cargo)
    grupos_sel = _multi_query_values(request, "grupo", grupo)

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await _ensure_consolidated_temp(db, actividad=True, sanciones=False, fichadas=False)
        async with db.execute(
            """
            SELECT tipo, patron, delta, prioridad
            FROM rrhh_francos_reglas
            WHERE active = 1
            ORDER BY prioridad, regla_id
            """
        ) as cur:
            rules = [dict(row) for row in await cur.fetchall()]

        base_visibility = _visibility_sql(auth, "l", "l.desc_sector_generico")
        initial_where = [base_visibility]
        initial_params: list[Any] = []
        _append_persona_filter(initial_where, initial_params, persona, record_alias="fi", legajero_alias="l", name_columns=("fi.nombre",))
        _append_multi_filter(initial_where, initial_params, "l.desc_sector_generico", sectores_sel)
        _append_multi_filter(initial_where, initial_params, "l.desc_funcion", cargos_sel)
        _append_multi_filter(initial_where, initial_params, "l.desc_grupo_personal", grupos_sel)
        async with db.execute(
            f"""
            SELECT fi.legajo,
                   COALESCE(NULLIF(TRIM(l.nombre), ''), NULLIF(TRIM(fi.nombre), ''), 'Sin nombre') nombre,
                   COALESCE(NULLIF(TRIM(l.desc_sector_generico), ''), '') sector,
                   COALESCE(NULLIF(TRIM(l.desc_funcion), ''), NULLIF(TRIM(l.desc_posicion), ''), '') funcion,
                   COALESCE(fi.saldo_inicial, 0) saldo_inicial,
                   COALESCE(fi.derecho, 0) derecho,
                   COALESCE(fi.disfrute, 0) disfrute,
                   fi.fecha_corte,
                   fi.fecha_corte_origen
            FROM rrhh_francos_inicial fi
            LEFT JOIN latest_legajero l ON l.legajo = fi.legajo
            WHERE {" AND ".join(initial_where)}
            """,
            tuple(initial_params),
        ) as cur:
            balances = {row["legajo"]: dict(row) for row in await cur.fetchall()}

        activity_where = [_visibility_sql(auth, "a", "COALESCE(l.desc_sector_generico, a.sector)")]
        activity_params: list[Any] = []
        if fecha_desde:
            activity_where.append("a.fecha >= ?")
            activity_params.append(fecha_desde)
        if fecha_hasta:
            activity_where.append("a.fecha <= ?")
            activity_params.append(fecha_hasta)
        _append_persona_filter(activity_where, activity_params, persona, record_alias="a", legajero_alias="l", name_columns=("a.empleado",))
        _append_multi_filter(activity_where, activity_params, "COALESCE(l.desc_sector_generico, a.sector)", sectores_sel)
        _append_multi_filter(activity_where, activity_params, "l.desc_funcion", cargos_sel)
        _append_multi_filter(activity_where, activity_params, "l.desc_grupo_personal", grupos_sel)
        async with db.execute(
            f"""
            SELECT a.legajo, a.fecha, a.empleado, a.sector, a.motivo, a.horario,
                   a.horario_teorico, a.aus_pres_codigo, a.ausentismo_clasificacion,
                   a.hs_100, a.hs_trab,
                   COALESCE(NULLIF(TRIM(l.nombre), ''), NULLIF(TRIM(a.empleado), ''), 'Sin nombre') nombre,
                   COALESCE(NULLIF(TRIM(l.desc_sector_generico), ''), NULLIF(TRIM(a.sector), ''), '') sector_legajero,
                   COALESCE(NULLIF(TRIM(l.desc_funcion), ''), NULLIF(TRIM(l.desc_posicion), ''), '') funcion
            FROM actividad_consolidada a
            LEFT JOIN latest_legajero l ON l.legajo = a.legajo
            WHERE {" AND ".join(activity_where)}
            ORDER BY a.fecha, a.legajo
            """,
            tuple(activity_params),
        ) as cur:
            activity_rows = [dict(row) for row in await cur.fetchall()]

    movements: list[dict[str, Any]] = []
    for row in activity_rows:
        delta, regla, tipo = _franco_delta(row, rules)
        if not delta:
            continue
        legajo = row["legajo"]
        corte = balances.get(legajo, {}).get("fecha_corte") or _francos_fecha_inicial()
        if row.get("fecha") and corte and row["fecha"] <= corte:
            continue
        item = balances.setdefault(
            legajo,
            {
                "legajo": legajo,
                "nombre": row.get("nombre") or "Sin nombre",
                "sector": row.get("sector_legajero") or row.get("sector") or "",
                "funcion": row.get("funcion") or "",
                "saldo_inicial": 0,
                "derecho": 0,
                "disfrute": 0,
                "fecha_corte": None,
                "fecha_corte_origen": None,
            },
        )
        item["nombre"] = item.get("nombre") or row.get("nombre") or "Sin nombre"
        item["sector"] = item.get("sector") or row.get("sector_legajero") or row.get("sector") or ""
        item["funcion"] = item.get("funcion") or row.get("funcion") or ""
        movement = {
            "fecha": row.get("fecha"),
            "legajo": legajo,
            "empleado": item["nombre"],
            "delta": delta,
            "tipo": tipo,
            "regla": regla,
            "motivo": row.get("motivo") or row.get("horario_teorico") or row.get("horario") or "",
            "hs_100": row.get("hs_100") or 0,
        }
        movements.append(movement)
        item["creditos"] = _to_float(item.get("creditos")) + (delta if delta > 0 else 0)
        item["debitos"] = _to_float(item.get("debitos")) + ((-delta) if delta < 0 else 0)
        item["movimientos"] = int(item.get("movimientos") or 0) + 1

    rows: list[dict[str, Any]] = []
    for item in balances.values():
        saldo_inicial = _to_float(item.get("saldo_inicial"))
        creditos = _to_float(item.get("creditos"))
        debitos = _to_float(item.get("debitos"))
        rows.append({
            **item,
            "creditos": creditos,
            "debitos": debitos,
            "movimientos": int(item.get("movimientos") or 0),
            "saldo_actual": saldo_inicial + creditos - debitos,
        })
    rows.sort(key=lambda item: (item["saldo_actual"], item["legajo"]))

    kpis = {
        "legajos": len(rows),
        "saldo_total": round(sum(_to_float(row.get("saldo_actual")) for row in rows), 1),
        "creditos": round(sum(_to_float(row.get("creditos")) for row in rows), 1),
        "debitos": round(sum(_to_float(row.get("debitos")) for row in rows), 1),
        "negativos": sum(1 for row in rows if _to_float(row.get("saldo_actual")) < 0),
    }
    return {"kpis": kpis, "rows": rows[:limit], "movimientos": movements[-500:]}


@router.get("/francos/candidatos")
async def get_francos_candidatos(
    request: Request,
    fecha_desde: str | None = None,
    fecha_hasta: str | None = None,
    persona: str = "",
    sector: str = "ALL",
    cargo: str = "ALL",
    grupo: str = "ALL",
    limit: int = Query(1000, ge=1, le=3000),
):
    auth = await _require_auth(request)
    sectores_sel = _multi_query_values(request, "sector", sector)
    cargos_sel = _multi_query_values(request, "cargo", cargo)
    grupos_sel = _multi_query_values(request, "grupo", grupo)
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await _ensure_consolidated_temp(db, actividad=True, sanciones=False, fichadas=False)
        async with db.execute(
            """
            SELECT tipo, patron, delta, prioridad
            FROM rrhh_francos_reglas
            WHERE active = 1
            ORDER BY prioridad, regla_id
            """
        ) as cur:
            rules = [dict(row) for row in await cur.fetchall()]

        where = [_visibility_sql(auth, "a", "COALESCE(l.desc_sector_generico, a.sector)")]
        params: list[Any] = []
        if fecha_desde:
            where.append("a.fecha >= ?")
            params.append(fecha_desde)
        if fecha_hasta:
            where.append("a.fecha <= ?")
            params.append(fecha_hasta)
        _append_persona_filter(where, params, persona, record_alias="a", legajero_alias="l", name_columns=("a.empleado",))
        _append_multi_filter(where, params, "COALESCE(l.desc_sector_generico, a.sector)", sectores_sel)
        _append_multi_filter(where, params, "l.desc_funcion", cargos_sel)
        _append_multi_filter(where, params, "l.desc_grupo_personal", grupos_sel)
        async with db.execute(
            f"""
            SELECT a.legajo, a.fecha, a.empleado, a.sector, a.motivo, a.horario,
                   a.horario_teorico, a.aus_pres_codigo, a.ausentismo_clasificacion,
                   a.hs_100, a.hs_trab,
                   COALESCE(fi.fecha_corte, ?) fecha_corte,
                   COALESCE(fi.saldo_inicial, 0) saldo_inicial,
                   COALESCE(NULLIF(TRIM(l.nombre), ''), NULLIF(TRIM(a.empleado), ''), 'Sin nombre') nombre,
                   COALESCE(NULLIF(TRIM(l.desc_sector_generico), ''), NULLIF(TRIM(a.sector), ''), '') sector_legajero,
                   COALESCE(NULLIF(TRIM(l.desc_funcion), ''), NULLIF(TRIM(l.desc_posicion), ''), '') funcion
            FROM actividad_consolidada a
            LEFT JOIN latest_legajero l ON l.legajo = a.legajo
            LEFT JOIN rrhh_francos_inicial fi ON fi.legajo = a.legajo
            WHERE {" AND ".join(where)}
            ORDER BY a.fecha DESC, a.legajo
            LIMIT ?
            """,
            (_francos_fecha_inicial(), *params, limit * 5),
        ) as cur:
            activity_rows = [dict(row) for row in await cur.fetchall()]

    candidatos: list[dict[str, Any]] = []
    for row in activity_rows:
        if row.get("fecha") and row.get("fecha_corte") and row["fecha"] <= row["fecha_corte"]:
            continue
        delta, regla, tipo = _franco_delta(row, rules)
        if not delta:
            continue
        candidatos.append({
            "fecha": row.get("fecha"),
            "fecha_corte": row.get("fecha_corte"),
            "legajo": row.get("legajo"),
            "empleado": row.get("nombre"),
            "sector": row.get("sector_legajero") or row.get("sector") or "",
            "funcion": row.get("funcion") or "",
            "tipo": tipo,
            "delta": delta,
            "regla": regla,
            "motivo": row.get("motivo") or row.get("horario_teorico") or row.get("horario") or "",
            "horario": row.get("horario_teorico") or row.get("horario") or "",
            "aus_pres_codigo": row.get("aus_pres_codigo") or "",
            "hs_100": row.get("hs_100") or 0,
        })
        if len(candidatos) >= limit:
            break
    return {
        "kpis": {
            "total": len(candidatos),
            "creditos": sum(1 for item in candidatos if item["delta"] > 0),
            "debitos": sum(1 for item in candidatos if item["delta"] < 0),
            "dias_netos": round(sum(_to_float(item["delta"]) for item in candidatos), 1),
        },
        "rows": candidatos,
    }


@router.get("/tnc")
async def get_tnc(
    request: Request, fecha_desde: str = "", fecha_hasta: str = "",
    sector: str = "ALL", cargo: str = "ALL", grupo: str = "ALL",
    persona: str = "", tipo_tnc: str = "", offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
):
    auth = await _require_auth(request)
    try:
        desde, hasta = date.fromisoformat(fecha_desde), date.fromisoformat(fecha_hasta)
        if hasta < desde or (hasta - desde).days > 365:
            raise ValueError()
    except ValueError:
        raise HTTPException(status_code=400, detail="Seleccione un rango de fechas válido de hasta 366 días.")

    where = ["t.fecha >= ?", "t.fecha <= ?", _visibility_sql(auth, "l", "l.desc_sector_generico")]
    args: list[Any] = [fecha_desde, fecha_hasta]
    if not _can_see_all(auth):
        where.append("l.legajo IS NOT NULL")
    for key, fallback, column in (("sector", sector, "l.desc_sector_generico"),
                                  ("cargo", cargo, "l.desc_funcion"),
                                  ("grupo", grupo, "l.desc_grupo_personal")):
        _append_multi_filter(where, args, column, _multi_query_values(request, key, fallback))
    _append_persona_filter(where, args, persona, record_alias="t", name_columns=())
    base_where, base_args = " AND ".join(where), list(args)
    if tipo_tnc:
        where.append("t.codigo_tnc = ?")
        args.append(tipo_tnc)
    filtered_where = " AND ".join(where)
    source = "FROM tnc_resumen_diario t LEFT JOIN latest_legajero l ON l.legajo = t.legajo"
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await _ensure_consolidated_temp(db, actividad=False, sanciones=False, fichadas=False)
        async with db.execute(f"SELECT COUNT(*) filas, COUNT(DISTINCT t.legajo) legajos, COALESCE(SUM(t.eventos), 0) eventos, COALESCE(SUM(t.minutos_total), 0) minutos, COALESCE(SUM(t.activos), 0) activos {source} WHERE {filtered_where}", args) as cursor:
            summary = dict(await cursor.fetchone())
        async with db.execute(f"SELECT t.*, l.nombre, l.desc_sector_generico sector, l.desc_funcion cargo, l.desc_grupo_personal grupo {source} WHERE {filtered_where} ORDER BY t.fecha DESC, t.legajo, t.codigo_tnc, t.empresa, t.almacen LIMIT ? OFFSET ?", [*args, limit, offset]) as cursor:
            rows = [dict(row) for row in await cursor.fetchall()]
        async with db.execute(f"SELECT t.codigo_tnc codigo, MAX(t.descripcion_tnc) descripcion {source} WHERE {base_where} GROUP BY t.codigo_tnc ORDER BY descripcion, codigo", base_args) as cursor:
            tipos = [dict(row) for row in await cursor.fetchall()]
        async with db.execute("SELECT fecha, sincronizado_at FROM tnc_resumen_sync WHERE fecha BETWEEN ? AND ? ORDER BY fecha", (fecha_desde, fecha_hasta)) as cursor:
            synced = [dict(row) for row in await cursor.fetchall()]
    synced_dates = {row["fecha"] for row in synced}
    missing = [(desde + timedelta(days=i)).isoformat() for i in range((hasta - desde).days + 1) if (desde + timedelta(days=i)).isoformat() not in synced_dates]
    return {"summary": summary, "rows": rows, "tipos": tipos, "offset": offset, "limit": limit,
            "coverage": {"sincronizados": len(synced), "faltantes": missing,
                         "ultima_sincronizacion": max((row["sincronizado_at"] for row in synced), default=None)}}


@router.get("/tnc/legajos")
async def get_tnc_legajos(request: Request, fecha_desde: str = "", fecha_hasta: str = "", sector: str = "ALL", cargo: str = "ALL", grupo: str = "ALL", persona: str = "", solo_excesos: bool = False, tipo_exceso: str = "", detalle_sector: str = "", detalle_cargo: str = "", ordenar_excesos: bool = False, exportar: bool = False):
    auth = await _require_auth(request)
    if tipo_exceso not in {'', 'fisiologicas', 'comedor', 'jfs'}:
        raise HTTPException(status_code=400, detail="Tipo de exceso inválido.")
    try:
        desde, hasta = date.fromisoformat(fecha_desde), date.fromisoformat(fecha_hasta)
        if hasta < desde or (hasta - desde).days > 365:
            raise ValueError()
    except ValueError:
        raise HTTPException(status_code=400, detail="Seleccione un rango de fechas válido de hasta 366 días.")
    where = ["t.fecha BETWEEN ? AND ?", "t.codigo_tnc IN ('0','16','79')", _visibility_sql(auth, "l", "l.desc_sector_generico")]
    args: list[Any] = [fecha_desde, fecha_hasta]
    if not _can_see_all(auth):
        where.append("l.legajo IS NOT NULL")
    for key, fallback, column in (("sector", sector, "l.desc_sector_generico"), ("cargo", cargo, "l.desc_funcion"), ("grupo", grupo, "l.desc_grupo_personal")):
        _append_multi_filter(where, args, column, _multi_query_values(request, key, fallback))
    _append_persona_filter(where, args, persona, record_alias="t", name_columns=())
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await _ensure_consolidated_temp(db, actividad=False, sanciones=False, fichadas=False)
        async with db.execute(f"""SELECT t.*, l.nombre, l.desc_sector_generico sector, l.desc_funcion cargo, l.desc_grupo_personal grupo
            FROM tnc_excesos_diarios t LEFT JOIN latest_legajero l ON l.legajo=t.legajo
            WHERE {' AND '.join(where)} ORDER BY t.legajo, t.fecha, t.codigo_tnc""", args) as cur:
            daily = [dict(row) for row in await cur.fetchall()]
        async with db.execute('SELECT fecha, sincronizado_at FROM tnc_resumen_sync WHERE fecha BETWEEN ? AND ? ORDER BY fecha', (fecha_desde, fecha_hasta)) as cur:
            synced = [dict(row) for row in await cur.fetchall()]
    people = {}
    for item in daily:
        legajo = item['legajo']
        person = people.setdefault(legajo, {'legajo': legajo, 'nombre': item['nombre'] or 'Sin datos', 'sector': item['sector'] or 'Sin datos', 'cargo': item['cargo'] or '', 'grupo': item['grupo'] or '', 'fisiologicas': 0, 'comedor': 0, 'jfs': 0, 'sin_evaluar': 0, 'detalle': []})
        key = {'0': 'comedor', '16': 'fisiologicas', '79': 'jfs'}[item['codigo_tnc']]
        if item['excedido'] is None:
            person['sin_evaluar'] += 1
        elif item['excedido']:
            person[key] += 1
        person['detalle'].append({'fecha': item['fecha'], 'tipo': {'0':'Salida comedor', '16':'Necesidades fisiológicas', '79':'JFS Necesidades fisiológicas'}[item['codigo_tnc']], 'minutos': item['minutos_total'], 'maximo': item['minutos_maximos'], 'excedido': item['excedido']})
    rows = sorted(people.values(), key=lambda r: (r['nombre'].casefold(), r['legajo']))
    if tipo_exceso:
        rows = [row for row in rows if row[tipo_exceso] > 0]
    elif solo_excesos:
        rows = [row for row in rows if row['fisiologicas'] or row['comedor'] or row['jfs']]
    if detalle_sector:
        rows = [row for row in rows if row['sector'] == detalle_sector]
    if detalle_cargo:
        rows = [row for row in rows if (row['cargo'] or 'Sin datos') == detalle_cargo]
    for row in rows:
        row['total_excesos'] = row['fisiologicas'] + row['comedor'] + row['jfs']
    if ordenar_excesos:
        rows.sort(key=lambda row: (-row['total_excesos'], row['nombre'].casefold(), row['legajo']))
    synced_dates = {item['fecha'] for item in synced}
    missing = [(desde + timedelta(days=i)).isoformat() for i in range((hasta-desde).days+1) if (desde + timedelta(days=i)).isoformat() not in synced_dates]
    if exportar:
        from openpyxl import Workbook
        from io import BytesIO
        book = Workbook()
        sheet = book.active
        sheet.title = 'Excesos TNC'
        sheet.append(['Legajo', 'Nombre', 'Sector', 'Cargo', 'Grupo', 'Necesidades fisiológicas', 'Salida comedor', 'JFS necesidades fisiológicas', 'Total excesos', 'Días sin evaluar'])
        for item in rows:
            values = [item[k] for k in ('legajo', 'nombre', 'sector', 'cargo', 'grupo', 'fisiologicas', 'comedor', 'jfs', 'total_excesos', 'sin_evaluar')]
            sheet.append([("'" + v if isinstance(v, str) and v.startswith(('=', '+', '-', '@')) else v) for v in values])
        sheet.freeze_panes = 'A2'
        info = book.create_sheet('Cobertura')
        info.append(['Desde', fecha_desde]); info.append(['Hasta', fecha_hasta]); info.append(['Días sin carga', ', '.join(missing) or 'Ninguno'])
        info.append(['Criterio', 'Días con minutos superiores al máximo diario, sin aplicar tolerancia.'])
        info.append(['Filtro de excesos', {'fisiologicas':'Necesidades fisiológicas', 'comedor':'Salida comedor', 'jfs':'JFS fisiológicas'}.get(tipo_exceso, 'Cualquier tipo' if solo_excesos else 'Todos los legajos')])
        output = BytesIO(); book.save(output); output.seek(0)
        return StreamingResponse(output, media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', headers={'Content-Disposition': 'attachment; filename="excesos_tnc.xlsx"'})
    return {'rows': rows, 'coverage': {'sincronizados': len(synced), 'faltantes': missing, 'ultima_sincronizacion': max((item['sincronizado_at'] for item in synced), default=None)}}


@router.get("/actividad")
async def get_actividad(
    request: Request,
    batch_id: int | None = None,
    fecha_desde: str = "",
    fecha_hasta: str = "",
    sector: str = "ALL",
    cargo: str = "ALL",
    grupo: str = "ALL",
    motivo: str = "ALL",
    persona: str = "",
    limit: int = Query(200, ge=1, le=1000),
):
    auth = await _require_auth(request)
    sectores_sel = _multi_query_values(request, "sector", sector)
    cargos_sel = _multi_query_values(request, "cargo", cargo)
    grupos_sel = _multi_query_values(request, "grupo", grupo)
    motivos_sel = _multi_query_values(request, "motivo", motivo)
    where = [_visibility_sql(auth, "a", "COALESCE(l.desc_sector_generico, a.sector)")]
    params: list[Any] = []
    if fecha_desde:
        where.append("a.fecha >= ?")
        params.append(fecha_desde)
    if fecha_hasta:
        where.append("a.fecha <= ?")
        params.append(fecha_hasta)
    _append_multi_filter(where, params, "COALESCE(l.desc_sector_generico, a.sector)", sectores_sel)
    _append_multi_filter(where, params, "COALESCE(l.desc_funcion, '')", cargos_sel)
    _append_multi_filter(where, params, "COALESCE(l.desc_grupo_personal, '')", grupos_sel)
    _append_multi_filter(where, params, "COALESCE(NULLIF(TRIM(a.motivo), ''), 'Sin motivo')", motivos_sel)
    _append_persona_filter(where, params, persona, record_alias="a", name_columns=("a.empleado",))
    params.append(limit)
    rows = await _query_rows(
        f"""
        {_with_consolidated(_sanciones_hechos_cte())}
        SELECT a.fecha, a.legajo, a.empleado, COALESCE(l.desc_sector_generico, a.sector) sector,
               a.horario, a.horario_teorico, a.ingreso_teorico, a.salida_teorica, a.horas_teoricas,
               a.entrada, a.salida, a.motivo, a.aus_pres_codigo,
               a.ausentismo_clasificacion, a.ausentismo_tratamiento,
               a.hs_trab, a.hs_ext_realiz, a.hs_50_autorizadas, a.hs_100,
               ROUND(a.tarde * 60, 0) tarde,
               (SELECT GROUP_CONCAT(
                   COALESCE(h.descripcion, 'Sanción') ||
                   ' · Creación: ' || COALESCE(h.creacion, 'Sin fecha') ||
                   ' · ' || COALESCE(h.detalle, '') ||
                   CASE WHEN h.pendiente_revision = 1 THEN ' · Pendiente de revisión' ELSE '' END ||
                   CASE WHEN h.observacion <> '' THEN ' · ' || h.observacion ELSE '' END, ' | ')
                FROM sanciones_hechos h
                WHERE h.legajo = a.legajo
                  AND h.fecha_hecho = a.fecha) sanciones_asociadas
        FROM actividad_consolidada a
        LEFT JOIN latest_legajero l ON l.legajo = a.legajo
        WHERE {' AND '.join(where)}
        ORDER BY a.fecha DESC, a.legajo
        LIMIT ?
        """,
        tuple(params),
    )
    for row in rows:
        if not row.get("ingreso_teorico"):
            row["ingreso_teorico"] = _time_minus_minutes(row.get("entrada"), row.get("tarde"))
    return {"rows": rows, "restricted": not _can_see_all(auth)}


@router.get("/fichadas")
async def get_fichadas(
    request: Request,
    batch_id: int | None = None,
    fecha_desde: str = "",
    fecha_hasta: str = "",
    sector: str = "ALL",
    cargo: str = "ALL",
    grupo: str = "ALL",
    legajo: str = "",
    persona: str = "",
    limit: int = Query(200, ge=1, le=1000),
):
    auth = await _require_auth(request)
    sectores_sel = _multi_query_values(request, "sector", sector)
    cargos_sel = _multi_query_values(request, "cargo", cargo)
    grupos_sel = _multi_query_values(request, "grupo", grupo)
    where = [_visibility_sql(auth, "f", "COALESCE(l.desc_sector_generico, '')")]
    params: list[Any] = []
    if fecha_desde:
        where.append("f.fecha >= ?")
        params.append(fecha_desde)
    if fecha_hasta:
        where.append("f.fecha <= ?")
        params.append(fecha_hasta)
    _append_multi_filter(where, params, "COALESCE(l.desc_sector_generico, '')", sectores_sel)
    _append_multi_filter(where, params, "COALESCE(l.desc_funcion, '')", cargos_sel)
    _append_multi_filter(where, params, "COALESCE(l.desc_grupo_personal, '')", grupos_sel)
    if legajo:
        where.append("f.legajo = ?")
        params.append(_norm_legajo(legajo))
    _append_persona_filter(where, params, persona, record_alias="f", name_columns=("f.empleado",))
    params.append(limit)
    rows = await _query_rows(
        f"""
        {_with_consolidated()}
        SELECT f.fecha_fichada, f.legajo, f.empleado, COALESCE(l.desc_sector_generico, '') sector,
               COALESCE(l.desc_funcion, '') cargo, f.sentido, f.ubicacion, f.origen, f.destino, f.tipo_lectura
        FROM fichadas_consolidadas f
        LEFT JOIN latest_legajero l ON l.legajo = f.legajo
        WHERE {' AND '.join(where)}
        ORDER BY f.fecha_fichada DESC
        LIMIT ?
        """,
        tuple(params),
    )
    return {"rows": rows, "restricted": not _can_see_all(auth)}


# La identidad no depende del ID ni del lote, que cambian al reimportar.
SANCION_IDENTIDAD = ("legajo", "inicio", "fin", "cod", "creacion", "descripcion", "causa_sancion", "descripcion_causa")
SANCION_SNAPSHOT = (*SANCION_IDENTIDAD, "nombre", "detalle", "desc_unidad_organizativa", "es_gerencia")


def _sancion_key(row):
    values = [str(row.get(field) or "") for field in SANCION_IDENTIDAD]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode("utf-8")).hexdigest()


def _sanciones_hechos_cte():
    match = " AND ".join(f"COALESCE(s.{field}, '') = COALESCE(json_extract(h.snapshot_json, '$.{field}'), '')" for field in SANCION_IDENTIDAD)
    source = ", ".join(f"s.{field}" for field in SANCION_SNAPSHOT)
    saved = ", ".join(f"json_extract(h.snapshot_json, '$.{field}') AS {field}" for field in SANCION_SNAPSHOT)
    return f"""sanciones_hechos AS (
        SELECT s.id, {source}, h.sancion_key, h.fecha_hecho, h.observacion,
               COALESCE(h.version, 0) version, h.updated_by, h.updated_at, 0 pendiente_revision
        FROM sanciones_consolidadas s LEFT JOIN rrhh_sancion_hechos h ON {match}
        UNION ALL
        SELECT NULL id, {saved}, h.sancion_key, h.fecha_hecho, h.observacion,
               h.version, h.updated_by, h.updated_at, 1 pendiente_revision
        FROM rrhh_sancion_hechos h
        WHERE NOT EXISTS (SELECT 1 FROM sanciones_consolidadas s WHERE {match})
    )"""


class SancionHechoRequest(BaseModel):
    source_id: int | None = None
    sancion_key: str = ""
    fecha_hecho: date | None = None
    observacion: str = ""
    version: int = 0


@router.post("/sanciones/fecha-hecho")
async def save_sancion_hecho(req: SancionHechoRequest, request: Request):
    auth = await _require_auth(request)
    _require_rrhh_write_role(auth)
    if req.fecha_hecho and req.fecha_hecho > date.today():
        raise HTTPException(400, "La fecha del hecho no puede ser futura.")
    if len(req.observacion) > 2000:
        raise HTTPException(400, "La observación admite hasta 2000 caracteres.")
    async with aiosqlite.connect(DB_PATH, timeout=30) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        snapshot = None
        key = req.sancion_key
        if req.source_id is not None:
            async with db.execute("SELECT * FROM rrhh_sanciones WHERE id = ?", (req.source_id,)) as cur:
                source = await cur.fetchone()
            if not source:
                raise HTTPException(409, "La sanción cambió. Actualizá la consulta antes de guardar.")
            snapshot = {field: dict(source).get(field) for field in SANCION_SNAPSHOT}
            if key and key != _sancion_key(snapshot):
                raise HTTPException(409, "La sanción cambió. Actualizá la consulta.")
            key = _sancion_key(snapshot)
        async with db.execute("SELECT * FROM rrhh_sancion_hechos WHERE sancion_key = ?", (key,)) as cur:
            old = await cur.fetchone()
        if snapshot is None:
            if not old:
                raise HTTPException(404, "Sanción no encontrada.")
            snapshot = json.loads(old["snapshot_json"])
        if (old["version"] if old else 0) != req.version:
            raise HTTPException(409, "Otra persona modificó la fecha. Actualizá la consulta.")
        fecha = req.fecha_hecho.isoformat() if req.fecha_hecho else None
        user, now = auth.get("username") or "", _now()
        new = {"fecha_hecho": fecha, "observacion": req.observacion.strip(), "version": req.version + 1}
        await db.execute("""INSERT INTO rrhh_sancion_hechos
            (sancion_key, snapshot_json, fecha_hecho, observacion, updated_by, updated_at, version)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sancion_key) DO UPDATE SET fecha_hecho=excluded.fecha_hecho,
            observacion=excluded.observacion, updated_by=excluded.updated_by,
            updated_at=excluded.updated_at, version=excluded.version""",
            (key, json.dumps(snapshot, ensure_ascii=False), fecha, new["observacion"], user, now, new["version"]))
        await db.execute("""INSERT INTO rrhh_sancion_hechos_audit
            (sancion_key, anterior_json, nuevo_json, usuario, fecha) VALUES (?, ?, ?, ?, ?)""",
            (key, json.dumps(dict(old), ensure_ascii=False) if old else None, json.dumps(new, ensure_ascii=False), user, now))
        await db.commit()
    return {"ok": True}


@router.get("/sanciones")
async def get_sanciones(
    request: Request,
    batch_id: int | None = None,
    fecha_desde: str = "",
    fecha_hasta: str = "",
    sector: str = "ALL",
    cargo: str = "ALL",
    grupo: str = "ALL",
    motivo: str = "ALL",
    persona: str = "",
    solo_reales: bool = False,
    criterio_fecha: str = "creacion",
    limit: int = Query(200, ge=1, le=1000),
):
    auth = await _require_auth(request)
    sectores_sel = _multi_query_values(request, "sector", sector)
    cargos_sel = _multi_query_values(request, "cargo", cargo)
    grupos_sel = _multi_query_values(request, "grupo", grupo)
    motivos_sel = _multi_query_values(request, "motivo", motivo)
    where = [_visibility_sql(auth, "s", "COALESCE(l.desc_sector_generico, s.desc_unidad_organizativa, '')")]
    params: list[Any] = []
    if criterio_fecha not in {"creacion", "hecho"}:
        raise HTTPException(400, "Criterio de fecha inválido.")
    fecha_expr = "s.fecha_hecho" if criterio_fecha == "hecho" else "COALESCE(s.creacion, s.inicio)"
    if fecha_desde:
        where.append(f"{fecha_expr} >= ?")
        params.append(fecha_desde)
    if fecha_hasta:
        where.append(f"{fecha_expr} <= ?")
        params.append(fecha_hasta)
    if solo_reales:
        where.append(f"TRIM(s.descripcion) IN ({', '.join('?' for _ in REAL_SANCIONES)})")
        params.extend(REAL_SANCIONES)
    _append_multi_filter(where, params, "COALESCE(l.desc_sector_generico, s.desc_unidad_organizativa, '')", sectores_sel)
    _append_multi_filter(where, params, "COALESCE(l.desc_funcion, '')", cargos_sel)
    _append_multi_filter(where, params, "COALESCE(l.desc_grupo_personal, '')", grupos_sel)
    if motivos_sel:
        placeholders = ", ".join("?" for _ in motivos_sel)
        where.append(f"(COALESCE(NULLIF(TRIM(s.descripcion), ''), 'Sin motivo') IN ({placeholders}) OR COALESCE(NULLIF(TRIM(s.descripcion_causa), ''), 'Sin motivo') IN ({placeholders}))")
        params.extend(motivos_sel)
        params.extend(motivos_sel)
    _append_persona_filter(where, params, persona, record_alias="s", name_columns=("s.nombre",))
    params.append(limit)
    rows = await _query_rows(
        f"""
        {_with_consolidated(_sanciones_hechos_cte())}
        SELECT s.id source_id, s.sancion_key, s.fecha_hecho, s.observacion, s.version, s.updated_by, s.updated_at, s.pendiente_revision, s.fin, s.legajo, s.nombre, COALESCE(l.desc_sector_generico, s.desc_unidad_organizativa, '') sector,
               COALESCE(l.desc_funcion, '') cargo, s.inicio, s.creacion, s.cod, s.descripcion,
               s.detalle, s.causa_sancion, s.descripcion_causa
        FROM sanciones_hechos s
        LEFT JOIN latest_legajero l ON l.legajo = s.legajo
        WHERE {' AND '.join(where)}
        ORDER BY COALESCE(s.creacion, s.inicio) DESC, s.legajo
        LIMIT ?
        """,
        tuple(params),
    )
    for row in rows:
        row["sancion_key"] = row.get("sancion_key") or _sancion_key(row)
    return {"rows": rows, "restricted": not _can_see_all(auth), "can_edit": auth.get("role") in FULL_ACCESS_ROLES}
