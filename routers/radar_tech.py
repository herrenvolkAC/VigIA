"""Acceso transversal al ultimo informe HTML de Radar Tech."""
from __future__ import annotations

import hashlib
import html
import logging
import os
from pathlib import Path
from urllib.parse import quote

import aiosqlite
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from db.auth import auth_db
from routers.auth_local import current_auth
from utils.usage_log import write_usage_db


logger = logging.getLogger("vigia.radar_tech")
router = APIRouter(tags=["radar-tech"])

DEFAULT_RADAR_DIR = r"\\130.93.103.18\IngenieriaCD\Radar"
RADAR_DIR = Path(os.getenv("RADAR_TECH_DIR", DEFAULT_RADAR_DIR).strip() or DEFAULT_RADAR_DIR)
# Interruptor de publicacion. Cambiar a True cuando Radar Tech quede aprobado.
RADAR_TECH_ENABLED = False

RADAR_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS auth_radar_seen (
    username TEXT PRIMARY KEY,
    document_version TEXT NOT NULL,
    document_name TEXT NOT NULL,
    seen_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
"""


async def _approved_auth(request: Request) -> dict:
    auth = await current_auth(request)
    if not auth:
        raise HTTPException(status_code=401, detail="No autenticado.")
    if auth.get("device_status") != "approved":
        raise HTTPException(status_code=403, detail="Dispositivo pendiente de aprobacion.")
    return auth


def _latest_document() -> tuple[Path, str] | None:
    try:
        files = [path for path in RADAR_DIR.iterdir() if path.is_file() and path.suffix.lower() in {".html", ".htm"}]
        if not files:
            return None
        latest = max(files, key=lambda path: (path.stat().st_mtime_ns, path.name.lower()))
        stat = latest.stat()
        signature = f"{latest.name}|{stat.st_size}|{stat.st_mtime_ns}"
        version = hashlib.sha256(signature.encode("utf-8")).hexdigest()
        return latest, version
    except OSError as exc:
        logger.warning("Radar Tech: no se pudo consultar %s: %s", RADAR_DIR, exc)
        return None


async def _seen_version(username: str) -> str | None:
    async with auth_db() as db:
        await db.execute(RADAR_SCHEMA_SQL)
        async with db.execute(
            "SELECT document_version FROM auth_radar_seen WHERE username = ?",
            (username,),
        ) as cursor:
            row = await cursor.fetchone()
        await db.commit()
    return str(row[0]) if row else None


@router.get("/api/radar-tech/status")
async def radar_status(request: Request):
    auth = await _approved_auth(request)
    if not RADAR_TECH_ENABLED:
        return {"available": False, "is_new": False, "name": None, "modified_at": None}
    document = _latest_document()
    if not document:
        return {"available": False, "is_new": False, "name": None, "modified_at": None}
    path, version = document
    stat = path.stat()
    return {
        "available": True,
        "is_new": await _seen_version(auth["username"]) != version,
        "name": path.name,
        "modified_at": stat.st_mtime,
        "url": "/radar-tech",
    }


@router.post("/api/radar-tech/seen")
async def radar_seen(request: Request):
    auth = await _approved_auth(request)
    if not RADAR_TECH_ENABLED:
        raise HTTPException(status_code=404, detail="Radar Tech no esta habilitado.")
    document = _latest_document()
    if not document:
        raise HTTPException(status_code=404, detail="No hay informes Radar disponibles.")
    path, version = document
    async with auth_db() as db:
        await db.execute(RADAR_SCHEMA_SQL)
        await db.execute(
            """
            INSERT INTO auth_radar_seen (username, document_version, document_name, seen_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(username) DO UPDATE SET
                document_version = excluded.document_version,
                document_name = excluded.document_name,
                seen_at = CURRENT_TIMESTAMP
            """,
            (auth["username"], version, path.name),
        )
        await db.commit()
    return {"ok": True, "name": path.name}


@router.get("/radar-tech", include_in_schema=False)
async def radar_page(request: Request):
    auth = await _approved_auth(request)
    if not RADAR_TECH_ENABLED:
        raise HTTPException(status_code=404, detail="Radar Tech no esta habilitado.")
    document = _latest_document()
    if not document:
        return HTMLResponse(
            "<h1>Radar Tech</h1><p>No hay informes HTML disponibles en este momento.</p>",
            status_code=404,
        )
    path, version = document
    write_usage_db(
        username=auth["username"],
        ip=request.client.host if request.client else "",
        module="radar_tech",
        action="open_page",
        action_text=f"Abrio Radar Tech: {path.name}",
        path="/radar-tech",
        method="GET",
        status_code=200,
        metadata={"document": path.name, "version": version},
    )
    document_url = f"/radar-tech/file/{quote(path.name)}"
    safe_name = html.escape(path.name)
    return HTMLResponse(
        f"""<!doctype html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Radar Tech · VigIA</title>
<style>
html,body{{height:100%;margin:0;background:#eef1ee;font-family:Arial,sans-serif;color:#17211b}}
.bar{{height:48px;box-sizing:border-box;display:flex;align-items:center;gap:12px;padding:0 16px;background:#fff;border-bottom:1px solid #cbd3cd}}
.bar strong{{font-size:14px}}.name{{font-size:12px;color:#66716a;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
.back{{margin-left:auto;color:#155b3d;text-decoration:none;font-size:12px;font-weight:700}}iframe{{display:block;width:100%;height:calc(100% - 49px);border:0;background:#fff}}
</style></head><body>
<div class="bar"><strong>Radar Tech</strong><span class="name">{safe_name}</span><a class="back" href="javascript:history.back()">Volver</a></div>
<iframe id="radar-document" src="{document_url}" sandbox="allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox" referrerpolicy="no-referrer"></iframe>
<script>document.getElementById('radar-document').addEventListener('load',()=>fetch('/api/radar-tech/seen',{{method:'POST',credentials:'same-origin'}}).catch(()=>{{}}));</script>
</body></html>""",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


@router.get("/radar-tech/file/{file_path:path}", include_in_schema=False)
async def radar_file(file_path: str, request: Request):
    await _approved_auth(request)
    if not RADAR_TECH_ENABLED:
        raise HTTPException(status_code=404, detail="Radar Tech no esta habilitado.")
    try:
        target = (RADAR_DIR / file_path).resolve()
        root = RADAR_DIR.resolve()
        target.relative_to(root)
    except (OSError, ValueError):
        raise HTTPException(status_code=404, detail="Archivo no encontrado.")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Archivo no encontrado.")
    return FileResponse(target, headers={"Cache-Control": "no-store, max-age=0"})
