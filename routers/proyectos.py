"""Planificador jerárquico compartido, sin dependencias entre tareas."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone, timedelta
from typing import Literal

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, model_validator

from db.paths import ROOT_DIR, resolve_db_path
from routers.auth_local import current_auth, user_has_module_access

router = APIRouter(prefix="/api/proyectos", tags=["proyectos"])
DB_PATH = resolve_db_path("VIGIA_PROYECTOS_DB_PATH", "proyectos.db", ROOT_DIR)
ARG_TZ = timezone(timedelta(hours=-3))
SCHEMA = """
CREATE TABLE IF NOT EXISTS tareas (
 id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES tareas(id),
 nombre TEXT NOT NULL, responsable TEXT NOT NULL,
 inicio TEXT NOT NULL, fin TEXT NOT NULL, avance REAL NOT NULL DEFAULT 0,
 estado TEXT NOT NULL DEFAULT 'pendiente', descripcion TEXT NOT NULL DEFAULT '',
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS tareas_parent ON tareas(parent_id);
CREATE TABLE IF NOT EXISTS horas (
 id INTEGER PRIMARY KEY, tarea_id INTEGER NOT NULL REFERENCES tareas(id),
 fecha TEXT NOT NULL, cantidad REAL NOT NULL, comentario TEXT NOT NULL,
 usuario TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS historial (
 id INTEGER PRIMARY KEY, tarea_id INTEGER NOT NULL REFERENCES tareas(id),
 accion TEXT NOT NULL, antes TEXT, despues TEXT, usuario TEXT NOT NULL,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS historial_tarea ON historial(tarea_id, id);
CREATE INDEX IF NOT EXISTS horas_tarea ON horas(tarea_id);
CREATE TABLE IF NOT EXISTS comentarios (
 id INTEGER PRIMARY KEY, tarea_id INTEGER NOT NULL REFERENCES tareas(id),
 texto TEXT NOT NULL, usuario TEXT NOT NULL,
 created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS comentarios_tarea ON comentarios(tarea_id, id DESC);
CREATE TABLE IF NOT EXISTS control (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL);
INSERT OR IGNORE INTO control VALUES (1, 0);
"""


@asynccontextmanager
async def connection():
    async with aiosqlite.connect(DB_PATH, timeout=15) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA foreign_keys=ON")
        yield db


async def init_proyectos_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    async with connection() as db:
        await db.executescript(SCHEMA)
        columns = {r[1] for r in await (await db.execute("PRAGMA table_info(tareas)")).fetchall()}
        for name, definition in {"version": "INTEGER NOT NULL DEFAULT 1", "inicio_real": "TEXT", "fin_real": "TEXT", "inicio_real_manual": "INTEGER NOT NULL DEFAULT 0"}.items():
            if name not in columns:
                await db.execute(f"ALTER TABLE tareas ADD COLUMN {name} {definition}")
        await db.commit()


async def require_access(request: Request):
    auth = await current_auth(request)
    if not auth:
        raise HTTPException(401, "No autenticado.")
    if auth.get("device_status") != "approved" or not await user_has_module_access(auth, "proyectos"):
        raise HTTPException(403, "No tenés acceso habilitado a Proyectos.")
    return auth


class TaskInput(BaseModel):
    revision: int = Field(default=0, ge=0)
    version: int | None = Field(default=None, ge=1)
    parent_id: int | None = Field(default=None, gt=0)
    nombre: str = Field(min_length=1, max_length=240)
    responsable: str = Field(min_length=1, max_length=120)
    inicio: date
    fin: date
    inicio_real: date | None = None
    fin_real: date | None = None
    avance: float = Field(default=0, ge=0, le=100)
    estado: Literal["pendiente", "en_curso", "cerrada"] = "pendiente"
    descripcion: str = Field(default="", max_length=5000)

    @model_validator(mode="after")
    def valid(self):
        self.nombre = self.nombre.strip()
        self.responsable = self.responsable.strip()
        if not self.nombre or not self.responsable:
            raise ValueError("Nombre y responsable son obligatorios.")
        if self.fin < self.inicio:
            raise ValueError("El fin no puede ser anterior al inicio.")
        if self.fin_real and not self.inicio_real:
            raise ValueError("Indicá el inicio real antes del fin real.")
        if self.inicio_real and self.fin_real and self.fin_real < self.inicio_real:
            raise ValueError("El fin real no puede ser anterior al inicio real.")
        today = datetime.now(ARG_TZ).date()
        if (self.inicio_real and self.inicio_real > today) or (self.fin_real and self.fin_real > today):
            raise ValueError("Las fechas reales no pueden ser futuras.")
        return self


class HoursInput(BaseModel):
    revision: int = Field(ge=0)
    fecha: date
    cantidad: float = Field(gt=0, le=24)
    comentario: str = Field(default="", max_length=1000)


class CommentInput(BaseModel):
    texto: str = Field(min_length=1, max_length=5000)

    @model_validator(mode="after")
    def valid(self):
        self.texto = self.texto.strip()
        if not self.texto:
            raise ValueError("El comentario no puede estar vacío.")
        return self


async def rows(db):
    return [dict(r) for r in await (await db.execute("SELECT * FROM tareas ORDER BY id")).fetchall()]


def summarize(tasks, today=None):
    """Iteración desde las hojas: cada hoja pesa una sola vez, aun con muchos niveles."""
    today = today or datetime.now(ARG_TZ).date()
    items = {t["id"]: dict(t, children=[], horas=0) for t in tasks}
    for t in items.values():
        if t["parent_id"] in items:
            items[t["parent_id"]]["children"].append(t["id"])
    pending = {i: len(t["children"]) for i, t in items.items()}
    queue = [i for i, n in pending.items() if n == 0]
    for i in queue:
        t = items[i]
        if not t["children"]:
            start, end = date.fromisoformat(t["inicio"]), date.fromisoformat(t["fin"])
            t["peso"] = max(1, (end - start).days)
            t["estimado"] = (100 if today >= end else 0) if end == start else max(0, min(100, (today-start).days / (end-start).days * 100))
        else:
            children = [items[c] for c in t["children"]]
            t["inicio"] = min(c["inicio"] for c in children)
            t["fin"] = max(c["fin"] for c in children)
            t["peso"] = sum(c["peso"] for c in children)
            for key in ("avance", "estimado"):
                t[key] = sum(c[key] * c["peso"] for c in children) / t["peso"]
            starts = [c.get("inicio_real") for c in children if c.get("inicio_real")]
            if not t.get("inicio_real_manual"):
                t["inicio_real"] = min(starts) if starts else None
            t["fin_real"] = max(c["fin_real"] for c in children) if all(c.get("fin_real") and c["avance"] >= 100 for c in children) else None
        t["estado"] = "cerrada" if t["avance"] >= 100 else "en_curso" if t["avance"] > 0 or t.get("inicio_real") else "pendiente"
        if t["estado"] == "cerrada":
            t["situacion"] = "cerrada_fuera_plazo" if t.get("fin_real") and t["fin_real"] > t["fin"] else "cerrada"
        else:
            t["situacion"] = "atrasada" if today.isoformat() > t["fin"] or t["avance"] < t["estimado"] - 0.05 or (today.isoformat() > t["inicio"] and not t.get("inicio_real") and t["avance"] == 0) else "en_fecha"
        parent = t["parent_id"]
        if parent in pending:
            pending[parent] -= 1
            if pending[parent] == 0:
                queue.append(parent)
    if len(queue) != len(items):
        raise HTTPException(409, "La jerarquía contiene un ciclo.")
    return items, queue


async def check_revision(db, revision):
    current = (await (await db.execute("SELECT revision FROM control WHERE id=1")).fetchone())[0]
    if current != revision:
        raise HTTPException(409, "Tu pantalla usa una versión anterior. Actualizala para editar esta tarea; el formulario conserva tus datos.")


async def touch_ancestors(db, tasks, *parents):
    affected = set()
    for parent in parents:
        while parent is not None and parent not in affected:
            affected.add(parent)
            parent = tasks[parent]["parent_id"]
    for task_id in affected:
        await db.execute("UPDATE tareas SET version=version+1 WHERE id=?", (task_id,))


async def record(db, task_id, action, before, after, username):
    await db.execute("INSERT INTO historial(tarea_id,accion,antes,despues,usuario) VALUES(?,?,?,?,?)",
                     (task_id, action, json.dumps(before, ensure_ascii=False) if before else None,
                      json.dumps(after, ensure_ascii=False), username))


async def finish(db):
    await db.execute("UPDATE control SET revision=revision+1 WHERE id=1")
    await db.commit()


@router.get("")
async def list_tasks(auth=Depends(require_access)):
    async with connection() as db:
        await db.execute("BEGIN")
        items, order = summarize(await rows(db))
        for task_id in reversed(order):
            task = items[task_id]
            parent = items.get(task["parent_id"])
            task["proyecto_id"] = parent["proyecto_id"] if parent else task_id
            task["responsable_proyecto"] = parent["responsable_proyecto"] if parent else task["responsable"]
            task["responsable_tarea"] = task["responsable"] if parent else None
        for task in items.values():
            task["ultimo_comentario"] = None
        async with db.execute("SELECT c.* FROM comentarios c JOIN (SELECT tarea_id, MAX(id) id FROM comentarios GROUP BY tarea_id) last ON c.id=last.id") as cursor:
            for row in await cursor.fetchall():
                items[row["tarea_id"]]["ultimo_comentario"] = dict(row, tarea_nombre=items[row["tarea_id"]]["nombre"])
        # El orden va de las hojas a las raíces, sin límite de profundidad.
        for task_id in order:
            task = items[task_id]
            parent = items.get(task["parent_id"])
            comment = task["ultimo_comentario"]
            if parent is not None and comment is not None:
                previous = parent["ultimo_comentario"]
                if previous is None or comment["id"] > previous["id"]:
                    parent["ultimo_comentario"] = comment
        for r in await (await db.execute("SELECT tarea_id, SUM(cantidad) total FROM horas GROUP BY tarea_id")).fetchall():
            items[r["tarea_id"]]["horas"] = r["total"]
        for i in order:
            parent = items[i]["parent_id"]
            if parent in items:
                items[parent]["horas"] += items[i]["horas"]
        revision = (await (await db.execute("SELECT revision FROM control WHERE id=1")).fetchone())[0]
    return {"tareas": list(items.values()), "revision": revision,
            "hoy": datetime.now(ARG_TZ).date().isoformat(), "usuario": auth["username"],
            "nombre_usuario": auth.get("display_name") or auth["username"]}


async def save_task(data, task_id, auth):
    async with connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        tasks = {t["id"]: t for t in await rows(db)}
        if task_id is not None and task_id not in tasks:
            raise HTTPException(404, "Tarea no encontrada.")
        if task_id is not None:
            if data.version is None:
                await check_revision(db, data.revision)
            elif tasks[task_id]["version"] != data.version:
                raise HTTPException(409, "Otro integrante modificó esta tarea o sus subtareas. Tus cambios siguen en el formulario; actualizá la tarea antes de reintentar.")
        parent = data.parent_id
        seen = {task_id} if task_id else set()
        while parent is not None:
            if parent in seen:
                raise HTTPException(400, "No se puede mover una tarea dentro de sus propias subtareas.")
            if parent not in tasks:
                raise HTTPException(400, "La tarea madre no existe.")
            seen.add(parent)
            parent = tasks[parent]["parent_id"]
        values = data.model_dump(mode="json", exclude={"revision", "version"})
        # Los resúmenes son derivados; sólo el cierre explícito se propaga a las hojas.
        children = [t["id"] for t in tasks.values() if t["parent_id"] == task_id] if task_id else []
        values["descripcion"] = values["descripcion"].strip()
        if (data.parent_id is None or children) and not values["descripcion"]:
            raise HTTPException(422, "La descripción de la tarea madre es obligatoria.")
        attaching = task_id is None or tasks[task_id]["parent_id"] != data.parent_id
        if attaching and data.parent_id is not None and not tasks[data.parent_id]["descripcion"].strip():
            raise HTTPException(422, "Completá la descripción de la tarea madre antes de agregarle subtareas.")
        closing = data.estado == "cerrada" or (not children and (data.avance == 100 or data.fin_real is not None))
        today = datetime.now(ARG_TZ).date().isoformat()
        if closing:
            values.update(avance=100, estado="cerrada")
        elif children:
            effective = summarize(list(tasks.values()))[0][task_id]
            values.update(avance=effective["avance"], estado=effective["estado"])
        else:
            values["estado"] = "en_curso" if data.avance > 0 or data.inicio_real else "pendiente"
        if children:
            aggregated = summarize(list(tasks.values()))[0]
            effective = aggregated[task_id]
            manual = tasks[task_id]["inicio_real_manual"]
            actual_start = effective.get("inicio_real")
            if "inicio_real" in data.model_fields_set and values["inicio_real"] != actual_start:
                manual = int(values["inicio_real"] is not None)
                actual_start = values["inicio_real"]
                if not manual:
                    child_starts = [aggregated[child].get("inicio_real") for child in children]
                    actual_start = min((d for d in child_starts if d), default=None)
            for key in ("inicio", "fin", "inicio_real", "fin_real"):
                values[key] = effective.get(key)
            values["inicio_real"] = actual_start
            values["inicio_real_manual"] = manual
            if closing:
                values["inicio_real"] = values["inicio_real"] or today
                values["fin_real"] = values["fin_real"] or today
        else:
            if "inicio_real" in data.model_fields_set and (task_id is None or values["inicio_real"] != tasks[task_id]["inicio_real"]):
                values["inicio_real_manual"] = int(values["inicio_real"] is not None)
            if task_id and "inicio_real" not in data.model_fields_set:
                values["inicio_real"] = tasks[task_id]["inicio_real"]
            if (values["avance"] > 0 or data.estado == "en_curso") and not values["inicio_real"]:
                values["inicio_real"] = today
            if closing:
                values["fin_real"] = values["fin_real"] or today
                values["inicio_real"] = values["inicio_real"] or values["fin_real"]
            else:
                values["fin_real"] = None
            values["estado"] = "cerrada" if closing else "en_curso" if values["avance"] > 0 or values["inicio_real"] else "pendiente"
        before = tasks.get(task_id)
        if task_id is None:
            keys = list(values)
            cur = await db.execute(f"INSERT INTO tareas({','.join(keys)}) VALUES({','.join('?' for _ in keys)})", list(values.values()))
            task_id = cur.lastrowid
        else:
            await db.execute(f"UPDATE tareas SET {','.join(k+'=?' for k in values)},version=version+1 WHERE id=?", [*values.values(), task_id])
        await record(db, task_id, "editar" if before else "crear", before, values, auth["username"])
        if closing and children:
            descendants = list(children)
            by_parent = {}
            for t in tasks.values():
                by_parent.setdefault(t["parent_id"], []).append(t["id"])
            for child in descendants:
                descendants.extend(by_parent.get(child, []))
                closed = dict(tasks[child], avance=100, estado="cerrada", inicio_real=tasks[child]["inicio_real"] or today, fin_real=tasks[child]["fin_real"] or today)
                await db.execute("UPDATE tareas SET avance=100, estado='cerrada', inicio_real=?, fin_real=?, version=version+1 WHERE id=?", (closed["inicio_real"], closed["fin_real"], child))
                await record(db, child, "cerrar_desde_madre", tasks[child],
                             closed, auth["username"])
        await touch_ancestors(db, tasks, data.parent_id, before["parent_id"] if before else None)
        await finish(db)
    return {"id": task_id, "ok": True}


@router.post("")
async def create_task(data: TaskInput, auth=Depends(require_access)):
    return await save_task(data, None, auth)


@router.put("/{task_id}")
async def update_task(task_id: int, data: TaskInput, auth=Depends(require_access)):
    return await save_task(data, task_id, auth)


@router.get("/{task_id}/detalle")
async def detail(task_id: int, auth=Depends(require_access)):
    async with connection() as db:
        tasks = await rows(db)
        if task_id not in {t["id"] for t in tasks}:
            raise HTTPException(404, "Tarea no encontrada.")
        # Filtrar mediante CTE evita límites de parámetros en jerarquías grandes.
        cte = "WITH RECURSIVE rama(id) AS (SELECT ? UNION ALL SELECT t.id FROM tareas t JOIN rama r ON t.parent_id=r.id) "
        history = [dict(r) for r in await (await db.execute(cte + "SELECT h.*, t.nombre FROM historial h JOIN tareas t ON t.id=h.tarea_id WHERE h.tarea_id IN (SELECT id FROM rama) ORDER BY h.id DESC LIMIT 500", (task_id,))).fetchall()]
        hours = [dict(r) for r in await (await db.execute(cte + "SELECT h.*, t.nombre FROM horas h JOIN tareas t ON t.id=h.tarea_id WHERE h.tarea_id IN (SELECT id FROM rama) ORDER BY h.fecha DESC, h.id DESC LIMIT 500", (task_id,))).fetchall()]
        comments = [dict(r) for r in await (await db.execute("SELECT * FROM comentarios WHERE tarea_id=? ORDER BY id DESC LIMIT 500", (task_id,))).fetchall()]
    return {"historial": history, "horas": hours, "comentarios": comments}


@router.post("/{task_id}/comentarios")
async def add_comment(task_id: int, data: CommentInput, auth=Depends(require_access)):
    async with connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        if not await (await db.execute("SELECT id FROM tareas WHERE id=?", (task_id,))).fetchone():
            raise HTTPException(404, "Tarea no encontrada.")
        cursor = await db.execute("INSERT INTO comentarios(tarea_id,texto,usuario) VALUES(?,?,?)", (task_id, data.texto, auth["username"]))
        comment = dict(await (await db.execute("SELECT * FROM comentarios WHERE id=?", (cursor.lastrowid,))).fetchone())
        await record(db, task_id, "agregar_comentario", None, {"texto": data.texto}, auth["username"])
        await finish(db)
    return {"ok": True, "comentario": comment}


@router.post("/{task_id}/horas")
async def add_hours(task_id: int, data: HoursInput, auth=Depends(require_access)):
    async with connection() as db:
        await db.execute("BEGIN IMMEDIATE")
        if not await (await db.execute("SELECT id FROM tareas WHERE id=?", (task_id,))).fetchone():
            raise HTTPException(404, "Tarea no encontrada.")
        values = data.model_dump(mode="json", exclude={"revision"})
        await db.execute("INSERT INTO horas(tarea_id,fecha,cantidad,comentario,usuario) VALUES(?,?,?,?,?)",
                         (task_id, values["fecha"], data.cantidad, data.comentario, auth["username"]))
        await record(db, task_id, "cargar_horas", None, values, auth["username"])
        await finish(db)
    return {"ok": True}
