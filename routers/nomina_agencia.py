import hashlib
import json
import logging
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from db.nomina_agencia import NOMINA_DB_PATH
from routers.analisis_premio_productividad import _query_oracle
from routers.auth_local import current_auth, user_has_module_access

router = APIRouter(prefix="/api/nomina-agencia", tags=["nomina-agencia"])
logger = logging.getLogger(__name__)
REQUESTED_EXIT = "Baja Solicitada"
ARGENTINA = timezone(timedelta(hours=-3))


@router.get("/legajero")
async def listar_legajero():
    try:
        rows = await run_in_threadpool(_query_oracle, """
            SELECT * FROM WF_ACTIVE_EMPLOYEE
            WHERE SUBDIVISION = :subdivision
            ORDER BY LEGAJO
        """, {"subdivision": "093"})
    except Exception:
        logger.exception("No se pudo consultar el legajero de la subdivisión 093")
        raise HTTPException(503, "No se pudo consultar Oracle. Intentá nuevamente.") from None
    confirmed = await run_in_threadpool(confirm_requested_exits, rows)
    return private_json({"rows": rows, "confirmedExitIds": list(confirmed)})


class LinkInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    badge: str = Field(min_length=1, max_length=50)
    agency: str = Field(min_length=1, max_length=120)
    start: date
    contractExpiry: date | None = None
    sector: str = Field(default="", max_length=160)
    uo: str = Field(default="", max_length=80)
    shift: str = Field(default="", max_length=80)
    continuity: str = Field(default="", max_length=120)
    reason: str = Field(default="", max_length=500)
    plannedExit: date | None = None


class NewLink(LinkInput):
    dni: str = Field(pattern=r"^[0-9]{7,8}$")
    name: str = Field(min_length=1, max_length=200)
    sex: str = Field(default="", max_length=50)


class EditLink(LinkInput):
    version: int = Field(ge=0)


class CloseLink(BaseModel):
    version: int = Field(ge=0)
    exit: date
    reason: str = Field(default="", max_length=500)


def private_json(data):
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


async def require_editor(request: Request):
    auth = await current_auth(request)
    if not auth or not await user_has_module_access(auth, "nomina_agencia_edicion"):
        raise HTTPException(403, "Tu usuario no tiene permiso de edición.")
    return auth["username"]


@contextmanager
def connect(write=False):
    if write:
        NOMINA_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    target = NOMINA_DB_PATH if write else f"{NOMINA_DB_PATH.as_uri()}?mode=ro"
    with closing(sqlite3.connect(target, uri=not write)) as db, db:
        db.row_factory = sqlite3.Row
        if write:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS vinculos_operativos (
                    id TEXT PRIMARY KEY, version INTEGER NOT NULL, datos TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS historial_nomina (
                    secuencia INTEGER PRIMARY KEY, vinculo TEXT NOT NULL, usuario TEXT NOT NULL,
                    accion TEXT NOT NULL, fecha TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    anterior TEXT, posterior TEXT NOT NULL
                );
            """)
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield db


def roster(db):
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    records = {}
    if {"nomina_importada", "origen"} <= tables:
        for row in db.execute("""
            SELECT n.*, o.celdas FROM nomina_importada n
            LEFT JOIN origen o ON o.hoja = 'ACTIVOS' AND o.fila = n.fila
        """):
            source = json.loads(row["celdas"]) if row["celdas"] else []
            raw_dni = str(source[4] or "").strip() if len(source) > 4 else ""
            dni = raw_dni.replace(".", "") if re.fullmatch(r"[0-9.]+", raw_dni) else ""
            if not re.fullmatch(r"[0-9]{7,8}", dni):
                dni = ""
            key = f'{row["agencia"].strip().casefold()}|{row["legajo"].strip().casefold()}'
            record_id = "excel-" + hashlib.sha256(key.encode()).hexdigest()
            records[record_id] = dict(
                id=record_id, version=0, dni=dni, name=row["nombre"], badge=row["legajo"],
                newBadge=row["legajo_logisu"], agency=row["agencia"], sector=row["descripcion_uo"],
                uo=row["uo"], status=row["estado"], continuity=row["continuidad"],
                start=row["ingreso"], expiry=row["hito_seis_meses"], exit=row["baja"],
            )
    if "vinculos_operativos" in tables:
        for row in db.execute("SELECT id, version, datos FROM vinculos_operativos"):
            records[row["id"]] = dict(json.loads(row["datos"]), version=row["version"])
    return records


def get_record(records, record_id):
    if record_id not in records:
        raise HTTPException(404, "No se encontró el vínculo.")
    return records[record_id]


def badge_key(value):
    badge = str(value or "").strip()
    return badge.lstrip("0") if badge.isdecimal() else badge.casefold()


def validate_link(data, records, record_id=None):
    for value in (data.contractExpiry, data.plannedExit):
        if value and value < data.start:
            raise HTTPException(422, "El vencimiento y la baja prevista deben ser posteriores o iguales al ingreso.")
    for record in records.values():
        if record["id"] == record_id or record["status"] == "Baja":
            continue
        if record["badge"].casefold() == data.badge.casefold() and record["agency"].casefold() == data.agency.casefold():
            raise HTTPException(409, "Ya existe un vínculo sin cerrar para esa agencia y legajo.")


def save(db, record, previous, actor, action):
    record["version"] = (previous["version"] if previous else 0) + 1
    payload = json.dumps(record, ensure_ascii=False)
    db.execute("""
        INSERT INTO vinculos_operativos (id, version, datos) VALUES (?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET version = excluded.version, datos = excluded.datos
    """, (record["id"], record["version"], payload))
    db.execute("""
        INSERT INTO historial_nomina (vinculo, usuario, accion, anterior, posterior)
        VALUES (?, ?, ?, ?, ?)
    """, (record["id"], actor, action, json.dumps(previous, ensure_ascii=False) if previous else None, payload))


def confirm_requested_exits(active, pending=None):
    active_badges = {badge_key(row["LEGAJO"]) for row in active} - {""}
    if not active_badges or not NOMINA_DB_PATH.is_file():
        return {}
    if pending is None:
        with connect() as db:
            pending = [record for record in roster(db).values() if record["status"] == REQUESTED_EXIT]
    today = datetime.now(ARGENTINA).date().isoformat()
    candidates = [
        record for record in pending
        if record["exitRequestedFor"] <= today and badge_key(record["badge"])
        and badge_key(record["badge"]) not in active_badges
    ]
    if not candidates:
        return {}
    confirmed = {}
    with connect(write=True) as db:
        current = roster(db)
        for candidate in candidates:
            previous = current.get(candidate["id"])
            if not previous or previous["status"] != REQUESTED_EXIT or previous["version"] != candidate["version"]:
                continue
            record = dict(previous, status="Baja", exit=previous["exitRequestedFor"],
                          exitReason=previous["exitRequestReason"],
                          exitConfirmedAt=datetime.now(timezone.utc).isoformat(timespec="seconds"))
            save(db, record, previous, "Sistema", "Baja confirmada por Legajero")
            confirmed[record["id"]] = record
    return confirmed


@router.get("/nomina")
def listar_nomina():
    if not NOMINA_DB_PATH.is_file():
        return private_json({"people": []})
    with connect() as db:
        records = roster(db)
    pending = [record for record in records.values() if record["status"] == "A verificar"]
    requests = [record for record in records.values() if record["status"] == REQUESTED_EXIT]
    if pending or requests:
        try:
            active = _query_oracle("""
                SELECT LEGAJO, GRUPO_PERS FROM WF_ACTIVE_EMPLOYEE
                WHERE SUBDIVISION = :subdivision
            """, {"subdivision": "093"})
        except Exception:
            logger.exception("No se pudo confirmar la vigencia de los vínculos de agencia")
        else:
            records.update(confirm_requested_exits(active, requests))
            active_badges = {badge_key(row["LEGAJO"]) for row in active if str(row["GRUPO_PERS"]).strip() == "2"}
            for person in pending:
                badge = badge_key(person["badge"])
                if badge and badge in active_badges:
                    person["status"] = "Activo"
                elif (person.get("continuity") or "").strip().casefold() == "no avanza":
                    person["status"] = "Baja"
                    person["inferredExit"] = True
    return private_json({"people": [
        {key: value for key, value in record.items() if key not in {"dni", "sex"}}
        for record in records.values()
    ]})


@router.post("/personas/buscar")
def buscar_persona(data: dict[str, str], actor: str = Depends(require_editor)):
    dni = data.get("dni", "").strip()
    if not re.fullmatch(r"[0-9]{7,8}", dni):
        raise HTTPException(422, "Ingresá un DNI de 7 u 8 dígitos.")
    if NOMINA_DB_PATH.is_file():
        with connect() as db:
            for record in roster(db).values():
                if record["dni"] == dni:
                    return private_json({"name": record["name"], "sex": record.get("sex", "")})
    return private_json(None)


@router.post("/vinculos", status_code=201)
def nuevo_ingreso(data: NewLink, actor: str = Depends(require_editor)):
    with connect(write=True) as db:
        records = roster(db)
        validate_link(data, records)
        existing = next((record for record in records.values() if record["dni"] == data.dni), None)
        record = dict(data.model_dump(mode="json"), id=str(uuid4()), status="Activo", expiry=None, exit=None, newBadge="")
        if existing:
            record.update(name=existing["name"], sex=existing.get("sex", ""))
        save(db, record, None, actor, "Ingreso")
    return JSONResponse({"id": record["id"]}, status_code=201, headers={"Cache-Control": "no-store"})


@router.put("/vinculos/{record_id}")
def editar_vinculo(record_id: str, data: EditLink, actor: str = Depends(require_editor)):
    with connect(write=True) as db:
        records = roster(db)
        previous = get_record(records, record_id)
        if previous["version"] != data.version:
            raise HTTPException(409, "El vínculo cambió. Actualizá la página antes de continuar.")
        validate_link(data, records if previous["status"] != "Baja" else {}, record_id)
        exit_date = previous.get("exit") or previous.get("exitRequestedFor")
        if exit_date and data.start.isoformat() > exit_date:
            raise HTTPException(422, "El ingreso no puede ser posterior a la baja registrada.")
        record = dict(previous, **data.model_dump(mode="json", exclude={"version"}))
        save(db, record, previous, actor, "Edición")
    return private_json({"id": record_id})


@router.post("/vinculos/{record_id}/solicitud-baja")
def solicitar_baja(record_id: str, data: CloseLink, actor: str = Depends(require_editor)):
    with connect(write=True) as db:
        previous = get_record(roster(db), record_id)
        if previous["version"] != data.version or previous["status"] in {"Baja", REQUESTED_EXIT}:
            raise HTTPException(409, "El vínculo cambió o ya tiene una baja registrada o solicitada.")
        if previous.get("start") and data.exit.isoformat() < previous["start"]:
            raise HTTPException(422, "La fecha solicitada no puede ser anterior al ingreso.")
        record = dict(previous, status=REQUESTED_EXIT, exitRequestedFor=data.exit.isoformat(),
                      exitRequestedBy=actor, exitRequestedAt=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                      exitRequestReason=data.reason.strip())
        save(db, record, previous, actor, "Solicitud de baja")
    return private_json({"id": record_id, "request": {
        key: record.get(key) for key in ("name", "badge", "agency", "sector", "uo", "shift",
                                         "exitRequestedFor", "exitRequestedBy", "exitRequestedAt", "exitRequestReason")
    }})


@router.post("/vinculos/{record_id}/baja")
def registrar_baja(record_id: str, data: CloseLink, actor: str = Depends(require_editor)):
    with connect(write=True) as db:
        previous = get_record(roster(db), record_id)
        if previous["version"] != data.version or previous["status"] in {"Baja", REQUESTED_EXIT}:
            raise HTTPException(409, "El vínculo cambió o ya está dado de baja.")
        if previous.get("start") and data.exit.isoformat() < previous["start"]:
            raise HTTPException(422, "La baja no puede ser anterior al ingreso.")
        record = dict(previous, status="Baja", exit=data.exit.isoformat(), exitReason=data.reason)
        save(db, record, previous, actor, "Baja")
    return private_json({"id": record_id})


@router.get("/vinculos/{record_id}/historial")
def ver_historial(record_id: str, actor: str = Depends(require_editor)):
    if not NOMINA_DB_PATH.is_file():
        return private_json([])
    with connect() as db:
        table = db.execute("SELECT 1 FROM sqlite_master WHERE name='historial_nomina'").fetchone()
        entries = [] if not table else [dict(row) for row in db.execute("""
            SELECT usuario, accion, fecha FROM historial_nomina
            WHERE vinculo = ? ORDER BY secuencia DESC
        """, (record_id,))]
    return private_json(entries)
