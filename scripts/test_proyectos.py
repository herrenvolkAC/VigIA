"""Pruebas aisladas: nunca escriben en las bases operativas."""
import sys
import asyncio
from pathlib import Path
from datetime import date

import httpx
import pytest
from fastapi import FastAPI

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from routers import proyectos as p


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setattr(p, "DB_PATH", tmp_path / "proyectos.db")
    async def auth(_request):
        return {"username": _request.headers.get("x-test-user", "equipo"), "device_status": "approved"}
    async def access(_auth, _module):
        return True
    monkeypatch.setattr(p, "current_auth", auth)
    monkeypatch.setattr(p, "user_has_module_access", access)
    async def users():
        return [{"username": "ana", "nombre": "Ana", "active": 1},
                {"username": "bruno", "nombre": "Bruno", "active": 1},
                {"username": "carla", "nombre": "Carla", "active": 1},
                {"username": "inactivo", "nombre": "Inactivo", "active": 0}]
    monkeypatch.setattr(p, "project_users", users)
    await p.init_proyectos_db()
    app = FastAPI()
    app.include_router(p.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def create(c, name, parent=None, **extra):
    revision = (await c.get("/api/proyectos")).json()["revision"]
    payload = dict(revision=revision, parent_id=parent, nombre=name, responsable="Ana",
                   inicio="2026-11-01", fin="2026-11-11", avance=0, descripcion="Objetivo del proyecto o etapa")
    payload.update(extra)
    r = await c.post("/api/proyectos", json=payload)
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def update(c, task_id, **extra):
    data = (await c.get("/api/proyectos")).json()
    task = next(t for t in data["tareas"] if t["id"] == task_id)
    payload = {k: task[k] for k in ("version", "parent_id", "nombre", "responsable", "inicio", "fin", "avance", "estado", "descripcion")}
    payload.update(revision=data["revision"], **extra)
    return await c.put(f"/api/proyectos/{task_id}", json=payload)


@pytest.mark.anyio
async def test_multilevel_rollup_close_reopen_history_hours(client):
    c = client
    root = await create(c, "Proyecto")
    stage = await create(c, "Etapa", root)
    leaf = await create(c, "Hoja", stage, avance=50)
    other = await create(c, "Otra hoja", root, fin="2026-11-21", avance=20)
    data = (await c.get("/api/proyectos")).json()
    tasks = {t["id"]:t for t in data["tareas"]}
    assert tasks[root]["avance"] == 30  # (50*10 + 20*20)/30; no doble conteo
    assert tasks[root]["fin"] == "2026-11-21"
    assert tasks[stage]["avance"] == 50
    r = await c.post(f"/api/proyectos/{leaf}/horas", json=dict(revision=data["revision"],fecha="2026-11-02",cantidad=2.5,comentario="Trabajo"))
    assert r.status_code == 200
    data = (await c.get("/api/proyectos")).json()
    assert next(t for t in data["tareas"] if t["id"]==root)["horas"] == 2.5
    assert (await update(c, root, estado="cerrada")).status_code == 200
    data = (await c.get("/api/proyectos")).json()
    assert all(t["avance"]==100 and t["estado"]=="cerrada" for t in data["tareas"])
    detail = (await c.get(f"/api/proyectos/{root}/detalle")).json()
    assert len(detail["horas"]) == 1
    assert sum(h["accion"]=="cerrar_desde_madre" for h in detail["historial"]) == 3
    assert all(h["usuario"]=="equipo" for h in detail["historial"])
    assert (await update(c, leaf, avance=40, estado="en_curso")).status_code == 200
    data = (await c.get("/api/proyectos")).json()
    tasks = {t["id"]:t for t in data["tareas"]}
    assert tasks[root]["avance"] == 80
    assert tasks[root]["estado"] == "en_curso"
    assert (await update(c, leaf, avance=100, estado="en_curso")).status_code == 200
    assert all(t["estado"]=="cerrada" for t in (await c.get("/api/proyectos")).json()["tareas"])


@pytest.mark.anyio
async def test_cycle_validation_and_concurrent_update(client):
    c = client
    root = await create(c, "Raíz")
    child = await create(c, "Hija", root)
    assert (await update(c, root, parent_id=child)).status_code == 400
    assert (await update(c, child, parent_id=child)).status_code == 400
    assert (await update(c, child, parent_id=999)).status_code == 400
    assert (await update(c, child, fin="2026-10-01")).status_code == 422
    assert (await update(c, child, avance=101)).status_code == 422
    assert (await update(c, child, nombre="  ")).status_code == 422
    assert (await update(c, child, responsable="Otro integrante")).status_code == 200
    r = await c.post("/api/proyectos", json=dict(revision=0, nombre="Obsoleta",descripcion="Nuevo proyecto independiente",responsable="Ana",inicio="2026-11-01",fin="2026-11-02"))
    assert r.status_code == 200
    assert len((await c.get("/api/proyectos")).json()["tareas"]) == 3
    # Mover subtarea a proyecto y volver a colocarla bajo la madre.
    assert (await update(c, child, parent_id=None)).status_code == 200
    assert (await update(c, child, parent_id=root)).status_code == 200


def payload(task, **changes):
    result = {key: task[key] for key in ("version", "parent_id", "nombre", "responsable", "inicio", "fin", "avance", "estado", "descripcion", "inicio_real", "fin_real")}
    result.update(changes)
    return result


@pytest.mark.anyio
async def test_two_users_create_and_edit_independent_tasks(client):
    c = client
    base = dict(revision=0, nombre="Proyecto A", descripcion="Objetivo", responsable="Ana", inicio="2026-10-01", fin="2026-10-31")
    results = await asyncio.gather(c.post("/api/proyectos", json=base, headers={"x-test-user":"ana"}),
                                   c.post("/api/proyectos", json=dict(base,nombre="Proyecto B"), headers={"x-test-user":"bea"}))
    assert [r.status_code for r in results] == [200,200]
    ids = [r.json()["id"] for r in results]
    data = (await c.get("/api/proyectos")).json()
    tasks = {t["id"]:t for t in data["tareas"]}
    a, b = payload(tasks[ids[0]], avance=20), payload(tasks[ids[1]], avance=30)
    assert (await c.put(f"/api/proyectos/{ids[0]}",json=a)).status_code == 200
    assert (await c.put(f"/api/proyectos/{ids[1]}",json=b)).status_code == 200
    # La misma versión de A no puede sobrescribir la edición recién guardada.
    assert (await c.put(f"/api/proyectos/{ids[0]}",json=dict(a,avance=80))).status_code == 409
    history = (await c.get(f"/api/proyectos/{ids[1]}/detalle")).json()["historial"]
    assert any(h["usuario"]=="bea" for h in history)
    # Las horas son aditivas y no bloquean por la revisión global.
    for _ in range(2):
        assert (await c.post(f"/api/proyectos/{ids[0]}/horas",json=dict(revision=0,fecha="2026-10-30",cantidad=1))).status_code==200


@pytest.mark.anyio
async def test_stale_parent_close_does_not_overwrite_new_descendant(client):
    c=client
    root=await create(c,"Proyecto")
    leaf=await create(c,"Primera",root)
    before=(await c.get("/api/proyectos")).json()
    stale=next(t for t in before["tareas"] if t["id"]==root)
    new=await create(c,"Segunda",root)
    assert (await c.put(f"/api/proyectos/{root}",json=payload(stale,estado="cerrada"))).status_code==409
    data=(await c.get("/api/proyectos")).json()
    tasks={t["id"]:t for t in data["tareas"]}
    # Dos hojas de la misma rama pueden editarse desde una misma foto del plan.
    assert (await c.put(f"/api/proyectos/{leaf}",json=payload(tasks[leaf],avance=10))).status_code==200
    assert (await c.put(f"/api/proyectos/{new}",json=payload(tasks[new],avance=20))).status_code==200


@pytest.mark.anyio
async def test_real_dates_validation_rollup_and_history(client):
    c=client
    root=await create(c,"Proyecto",inicio="2026-10-01",fin="2026-10-31")
    a=await create(c,"A",root,inicio="2026-10-01",fin="2026-10-10")
    b=await create(c,"B",root,inicio="2026-10-11",fin="2026-10-31")
    assert (await update(c,a,inicio_real="2026-10-02",fin_real="2026-10-12")).status_code==200
    assert (await update(c,b,inicio_real="2026-10-13",fin_real="2026-11-01")).status_code==200
    tasks={t["id"]:t for t in (await c.get("/api/proyectos")).json()["tareas"]}
    assert tasks[root]["inicio_real"]=="2026-10-02"
    assert tasks[root]["fin_real"]=="2026-11-01"
    assert tasks[root]["avance"]==100
    assert tasks[root]["situacion"]=="cerrada_fuera_plazo"
    assert (await update(c,b,inicio_real="2026-10-13",fin_real="2026-10-01")).status_code==422
    assert (await update(c,b,inicio_real=None,fin_real="2026-10-15")).status_code==422
    assert (await update(c,b,inicio_real="2099-01-01")).status_code==422
    assert (await update(c,b,avance=40,estado="en_curso")).status_code==200
    tasks={t["id"]:t for t in (await c.get("/api/proyectos")).json()["tareas"]}
    assert tasks[root]["fin_real"] is None
    assert tasks[root]["situacion"]=="atrasada"
    detail=(await c.get(f"/api/proyectos/{root}/detalle")).json()
    assert any('2026-10-12' in h["despues"] for h in detail["historial"])


@pytest.mark.anyio
async def test_migration_keeps_existing_data(tmp_path,monkeypatch):
    monkeypatch.setattr(p,"DB_PATH",tmp_path/"legacy.db")
    async with p.connection() as db:
        await db.executescript(p.SCHEMA)
        await db.execute("INSERT INTO tareas(nombre,responsable,inicio,fin) VALUES('Existente','Ana','2026-10-01','2026-10-31')")
        await db.commit()
    await p.init_proyectos_db()
    await p.init_proyectos_db()  # Idempotente al reiniciar.
    async with p.connection() as db:
        data=await p.rows(db)
    assert len(data)==1 and data[0]["nombre"]=="Existente"
    assert data[0]["version"]==1 and data[0]["inicio_real"] is None
    assert data[0]["inicio_real_manual"]==0
    assert data[0]["planner_url"]==""


@pytest.mark.anyio
async def test_historical_actual_start_editable_on_mother_and_preserved(client):
    c=client
    root=await create(c,"Proyecto histórico",inicio="2025-01-01",fin="2025-12-31")
    leaf=await create(c,"Trabajo",root,inicio="2025-01-01",fin="2025-12-31",avance=25,inicio_real="2025-02-01")
    tasks={t["id"]:t for t in (await c.get("/api/proyectos")).json()["tareas"]}
    assert tasks[root]["inicio_real"]=="2025-02-01"
    assert (await update(c,root,inicio_real="2025-01-15")).status_code==200
    assert (await update(c,leaf,inicio_real="2025-01-20",avance=50)).status_code==200
    tasks={t["id"]:t for t in (await c.get("/api/proyectos")).json()["tareas"]}
    assert tasks[root]["inicio_real"]=="2025-01-15"
    assert tasks[root]["inicio_real_manual"]==1
    assert tasks[leaf]["inicio_real"]=="2025-01-20"
    assert (await c.put(f"/api/proyectos/{root}",json=payload(tasks[root],nombre="Nombre actualizado"))).status_code==200
    tasks={t["id"]:t for t in (await c.get("/api/proyectos")).json()["tareas"]}
    assert tasks[root]["inicio_real"]=="2025-01-15"
    assert (await update(c,root,inicio_real=None)).status_code==200
    tasks={t["id"]:t for t in (await c.get("/api/proyectos")).json()["tareas"]}
    assert tasks[root]["inicio_real"]=="2025-01-20"
    assert tasks[root]["inicio_real_manual"]==0
    historical=await create(c,"Inicio informado antes de cargar subtareas",inicio_real="2025-01-10")
    await create(c,"Subtarea agregada luego",historical,inicio_real="2025-02-01",avance=30)
    tasks={t["id"]:t for t in (await c.get("/api/proyectos")).json()["tareas"]}
    assert tasks[historical]["inicio_real"]=="2025-01-10"
    assert tasks[historical]["inicio_real_manual"]==1


@pytest.mark.anyio
async def test_project_owner_inherited_without_overwriting_task_assignments(client):
    c=client
    root=await create(c,"Proyecto A",responsable="Ana")
    stage=await create(c,"Etapa",root,responsable="Bruno")
    leaf=await create(c,"Ejecución",stage,responsable="Carla")
    other=await create(c,"Proyecto B",responsable="Diego")
    async def snapshot():
        return {t["id"]:t for t in (await c.get("/api/proyectos")).json()["tareas"]}
    tasks=await snapshot()
    assert tasks[root]["responsable_proyecto"]=="Ana"
    assert tasks[root]["responsable_tarea"] is None
    assert tasks[stage]["responsable_proyecto"]=="Ana"
    assert tasks[stage]["responsable_tarea"]=="Bruno"
    assert tasks[leaf]["proyecto_id"]==root
    assert tasks[leaf]["responsable_proyecto"]=="Ana"
    assert tasks[leaf]["responsable_tarea"]=="Carla"
    assert (await update(c,root,responsable="Elena")).status_code==200
    tasks=await snapshot()
    assert tasks[leaf]["responsable_proyecto"]=="Elena"
    assert tasks[leaf]["responsable"]=="Carla"
    assert (await update(c,stage,parent_id=other)).status_code==200
    tasks=await snapshot()
    assert tasks[leaf]["proyecto_id"]==other
    assert tasks[leaf]["responsable_proyecto"]=="Diego"
    assert tasks[leaf]["responsable_tarea"]=="Carla"


@pytest.mark.anyio
async def test_planner_link_saved_preserved_inherited_and_validated(client):
    c=client
    link="https://planner.cloud.microsoft/ui/web/premiumplan/e94d40bc-6fc8-4fba-b41b-3d8ba3026956?taskId=48f60c26-0d3d-4061-8c0f-adf7c313b3c0"
    root=await create(c,"Con vínculo",planner_url="  "+link+"  ")
    leaf=await create(c,"Trabajo",root)
    tasks={t["id"]:t for t in (await c.get("/api/proyectos")).json()["tareas"]}
    assert tasks[root]["planner_url"]==link
    assert tasks[root]["planner_target"]["plan_id"]=="e94d40bc-6fc8-4fba-b41b-3d8ba3026956"
    assert tasks[root]["planner_target"]["task_id"]=="48f60c26-0d3d-4061-8c0f-adf7c313b3c0"
    assert tasks[leaf]["planner_url"]==""
    assert tasks[leaf]["planner_url_proyecto"]==link
    assert tasks[leaf]["planner_target"]["task_id"] is None  # Abrir el proyecto no vincula la subtarea al mismo destino.
    # Un cliente previo que no envía el campo no debe borrarlo.
    assert (await update(c,root,nombre="Nombre nuevo")).status_code==200
    tasks={t["id"]:t for t in (await c.get("/api/proyectos")).json()["tareas"]}
    assert tasks[root]["planner_url"]==link
    for value in ["javascript:alert(1)","http://planner.cloud.microsoft/plan", "https://planner.cloud.microsoft.evil.test/", "https://user:secret@planner.cloud.microsoft/", "https://@planner.cloud.microsoft/", "https://planner.cloud.microsoft:8888/", "https://planner.cloud.microsoft/\nmalformed", "https://planner.cloud.microsoft\\evil.test/"]:
        assert (await update(c,root,planner_url=value)).status_code==422,value
    assert (await update(c,root,planner_url="")).status_code==200
    tasks={t["id"]:t for t in (await c.get("/api/proyectos")).json()["tareas"]}
    assert tasks[leaf]["planner_url_proyecto"]==""
    history=(await c.get(f"/api/proyectos/{root}/detalle")).json()["historial"]
    assert any(link in h["despues"] for h in history)


@pytest.mark.parametrize("task_id",["48F60C26-0D3D-4061-8C0F-ADF7C313B3C0","F1C855E2-FAEF-4CD5-8CAD-87F7B5C9F614"])
def test_planner_shared_task_links_identify_same_plan_and_distinct_tasks(task_id):
    url=f"https://planner.cloud.microsoft/ui/web/v1/premiumplan/e94d40bc-6fc8-4fba-b41b-3d8ba3026956/org/7d59caab-b4fb-435c-92bc-4e3a3c8618fd/task/{task_id}?tid=bac8253f-d16b-4add-ab33-f62a43fde7f7"
    target=p.planner_target(url)
    assert target=={"plan_id":"e94d40bc-6fc8-4fba-b41b-3d8ba3026956","task_id":task_id.lower(),"tenant_id":"bac8253f-d16b-4add-ab33-f62a43fde7f7"}
    assert p.planner_target(url.split('/task/')[0])["task_id"] is None



@pytest.mark.anyio
async def test_mother_description_required_on_creation_and_edit(client):
    c=client
    base=dict(nombre="Proyecto",responsable="Ana",inicio="2026-11-01",fin="2026-11-11")
    for desc in ("", "   \n "):
        response=await c.post("/api/proyectos",json=dict(base,descripcion=desc))
        assert response.status_code==422
        assert "descripción" in response.json()["detail"]
    root=await create(c,"Madre",descripcion="  Objetivo documentado  ")
    task=next(t for t in (await c.get("/api/proyectos")).json()["tareas"] if t["id"]==root)
    assert task["descripcion"]=="Objetivo documentado"
    assert (await update(c,root,descripcion="\t")).status_code==422
    stage=await create(c,"Etapa",root,descripcion="")  # Hoja: opcional.
    assert (await c.post("/api/proyectos",json=dict(base,parent_id=stage,nombre="Nieto"))).status_code==422
    assert (await update(c,stage,descripcion="Descripción de la etapa")).status_code==200
    await create(c,"Subtarea",stage,descripcion="")
    assert (await update(c,stage,descripcion="",nombre="Etapa editada")).status_code==422
    assert (await update(c,stage,descripcion="Descripción de la etapa")).status_code==200


@pytest.mark.anyio
async def test_comments_latest_dates_permissions_and_concurrency(client,monkeypatch):
    c=client
    root=await create(c,"Madre")
    leaf=await create(c,"Subtarea",root,descripcion="")
    original=next(t for t in (await c.get("/api/proyectos")).json()["tareas"] if t["id"]==leaf)
    for text in ("", "  \n ", "x"*5001):
        assert (await c.post(f"/api/proyectos/{leaf}/comentarios",json={"texto":text})).status_code==422
    assert (await c.post("/api/proyectos/99999/comentarios",json={"texto":"No existe"})).status_code==404
    results=await asyncio.gather(
        c.post(f"/api/proyectos/{leaf}/comentarios",json={"texto":" Demora por falta de materiales "},headers={"x-test-user":"ana"}),
        c.post(f"/api/proyectos/{leaf}/comentarios",json={"texto":"Avance completado al 50 %"},headers={"x-test-user":"bea"}))
    assert all(r.status_code==200 for r in results)
    assert all(r.json()["comentario"]["created_at"] for r in results)
    comments=(await c.get(f"/api/proyectos/{leaf}/detalle")).json()["comentarios"]
    assert len(comments)==2 and comments[0]["id"]>comments[1]["id"]
    assert {r["usuario"] for r in comments}=={"ana","bea"}
    tasks={t["id"]:t for t in (await c.get("/api/proyectos")).json()["tareas"]}
    assert tasks[leaf]["ultimo_comentario"]["id"]==comments[0]["id"]
    assert tasks[root]["ultimo_comentario"]["id"]==comments[0]["id"]
    assert tasks[root]["ultimo_comentario"]["tarea_nombre"]=="Subtarea"
    assert tasks[leaf]["version"]==original["version"]
    assert (await c.put(f"/api/proyectos/{leaf}",json=payload(original,avance=50))).status_code==200
    assert len((await c.get(f"/api/proyectos/{leaf}/detalle")).json()["comentarios"])==2
    history=(await c.get(f"/api/proyectos/{leaf}/detalle")).json()["historial"]
    assert sum(r["accion"]=="agregar_comentario" for r in history)==2
    async def denied(_auth,_module):
        return False
    monkeypatch.setattr(p,"user_has_module_access",denied)
    assert (await c.post(f"/api/proyectos/{leaf}/comentarios",json={"texto":"Denegado"})).status_code==403


@pytest.mark.anyio
async def test_latest_comment_across_multiple_levels_and_siblings(client):
    c=client
    root=await create(c,"Proyecto")
    stage=await create(c,"Etapa",root)
    leaf=await create(c,"Subtarea profunda",stage)
    sibling=await create(c,"Otra rama",root)
    other=await create(c,"Proyecto independiente")
    async def comment(task_id,text):
        result=await c.post(f"/api/proyectos/{task_id}/comentarios",json={"texto":text})
        assert result.status_code==200
        return result.json()["comentario"]["id"]
    await comment(root,"Comentario de la madre")
    deep=await comment(leaf,"Avance desde tercer nivel")
    await comment(other,"No se mezcla con el otro proyecto")
    tasks={t["id"]:t for t in (await c.get("/api/proyectos")).json()["tareas"]}
    assert tasks[root]["ultimo_comentario"]["id"]==deep
    assert tasks[stage]["ultimo_comentario"]["id"]==deep
    assert tasks[root]["ultimo_comentario"]["tarea_id"]==leaf
    latest=await comment(sibling,"Motivo de retraso en otra rama")
    tasks={t["id"]:t for t in (await c.get("/api/proyectos")).json()["tareas"]}
    assert tasks[root]["ultimo_comentario"]["id"]==latest
    assert tasks[stage]["ultimo_comentario"]["id"]==deep
    own=await comment(root,"Nueva actualización general")
    tasks={t["id"]:t for t in (await c.get("/api/proyectos")).json()["tareas"]}
    assert tasks[root]["ultimo_comentario"]["id"]==own
    assert tasks[leaf]["ultimo_comentario"]["id"]==deep


@pytest.mark.anyio
async def test_api_permissions(client, monkeypatch):
    async def absent(_request):
        return None
    monkeypatch.setattr(p,"current_auth",absent)
    assert (await client.get("/api/proyectos")).status_code == 401
    async def pending(_request):
        return {"username":"x","device_status":"pending"}
    monkeypatch.setattr(p,"current_auth",pending)
    assert (await client.get("/api/proyectos")).status_code == 403
    async def approved(_request):
        return {"username":"x","device_status":"approved"}
    async def denied(_auth,_module):
        return False
    monkeypatch.setattr(p,"current_auth",approved)
    monkeypatch.setattr(p,"user_has_module_access",denied)
    assert (await client.get("/api/proyectos")).status_code == 403
    assert (await client.post("/api/proyectos",json=dict(revision=0,nombre="x",responsable="x",inicio="2026-11-01",fin="2026-11-02"))).status_code == 403


def test_calendar_boundaries_and_deep_hierarchy():
    def task(i, parent, start="2026-11-01",end="2026-11-11",progress=0):
        return dict(id=i,parent_id=parent,inicio=start,fin=end,avance=progress)
    t=[task(1,None)]
    for today, expected in [(date(2026,10,31),0),(date(2026,11,1),0),(date(2026,11,6),50),(date(2026,11,11),100),(date(2026,11,12),100)]:
        assert p.summarize(t,today)[0][1]["estimado"] == expected
    assert p.summarize([task(1,None,end="2026-11-01")],date(2026,11,1))[0][1]["estimado"]==100
    deep=[task(i,i-1 if i>1 else None,progress=70) for i in range(1,1501)]
    items, order = p.summarize(deep,date(2026,11,6))
    assert len(order)==1500
    assert items[1]["avance"]==70
    assert items[1]["estimado"]==50


@pytest.mark.anyio
async def test_real_app_page_and_api_gate(client, monkeypatch):
    import main
    from routers.auth_local import APP_MODULE_IDS
    assert "proyectos" in APP_MODULE_IDS
    monkeypatch.setattr(main, "write_usage_log", lambda *a, **kw: None)
    async def absent(_request):
        return None
    monkeypatch.setattr(main, "current_auth", absent)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as c:
        assert (await c.get("/proyectos")).status_code == 303
        assert (await c.get("/api/proyectos")).status_code == 401
        async def approved(_request):
            return {"username":"equipo","device_status":"approved","role":"user"}
        async def denied(_auth,_module):
            return False
        monkeypatch.setattr(main,"current_auth",approved)
        monkeypatch.setattr(main,"user_has_module_access",denied)
        assert (await c.get("/proyectos.html")).status_code == 303
        assert (await c.get("/api/proyectos")).status_code == 403
        async def allowed(_auth,_module):
            return True
        monkeypatch.setattr(main,"user_has_module_access",allowed)
        assert (await c.get("/proyectos")).status_code == 200
        assert (await c.get("/api/proyectos")).status_code == 200

@pytest.mark.anyio
async def test_team_summary_filters_period_and_roles(client):
    root = await create(client, 'Proyecto resumen', responsable='Adrián')
    leaf = await create(client, 'Validaciones', root, responsable='RRHH', avance=40)
    other = await create(client, 'Proyecto excluido', responsable='Otra persona')
    async with p.connection() as db:
        await db.execute("UPDATE historial SET created_at='2026-11-15 02:59:59'")
        await db.execute("INSERT INTO comentarios(tarea_id,texto,usuario,created_at) VALUES(?,?,?,?)", (leaf,'Esperamos validación','Ana','2026-11-16 02:59:59'))
        await db.execute("INSERT INTO comentarios(tarea_id,texto,usuario,created_at) VALUES(?,?,?,?)", (leaf,'Fuera de período','Ana','2026-11-16 03:00:00'))
        await db.commit()
    body = dict(tareas=[root],desde='2026-11-15',hasta='2026-11-15',agrupar='proyecto')
    r = await client.post('/api/proyectos/resumen',json=body)
    assert r.status_code == 200, r.text
    text = r.json()['texto']
    assert 'Adrián' in text and 'Ahora:' in text
    assert 'Esperamos validación' in text
    assert 'Fuera de período' not in text and 'Proyecto excluido' not in text
    assert '15/11 a las 23:59' in text
    assert 'comentó el' in text
    body.update(tareas=[root,leaf],agrupar='tarea')
    r = await client.post('/api/proyectos/resumen',json=body)
    assert r.json()['registros'] == 1
    assert 'RRHH' in r.json()['texto'] and 'Ahora:' in r.json()['texto']
    assert (await client.post('/api/proyectos/resumen',json={**body,'tareas':[]})).json()['registros'] == 0
    assert (await client.post('/api/proyectos/resumen',json={**body,'tareas':[999999]})).status_code == 409
    assert (await client.post('/api/proyectos/resumen',json={**body,'hasta':'2026-11-14'})).status_code == 422

@pytest.mark.anyio
async def test_project_collaborators_rollup_history_and_old_client(client):
    root = await create(client, 'Equipo compartido', responsable_usuario='ana', corresponsables=['bruno','bruno'])
    child = await create(client, 'Trabajo puntual', root, responsable='Carla')
    grandchild = await create(client, 'Trabajo detallado', child, responsable='Carla')
    tasks = {t['id']:t for t in (await client.get('/api/proyectos')).json()['tareas']}
    assert tasks[root]['responsable'] == 'Ana'
    assert tasks[root]['responsable_usuario'] == 'ana'
    assert tasks[root]['corresponsables'] == [{'username':'bruno','nombre':'Bruno'}]
    assert tasks[grandchild]['responsables_proyecto'] == tasks[root]['responsables_proyecto']
    assert tasks[grandchild]['responsable_tarea'] == 'Carla'
    assert len(tasks) == 3
    assert (await update(client,root,descripcion='Cambio desde cliente antiguo')).status_code == 200
    task = next(t for t in (await client.get('/api/proyectos')).json()['tareas'] if t['id']==root)
    assert task['responsable_usuario'] == 'ana' and len(task['corresponsables']) == 1
    assert (await update(client,root,corresponsables=['carla'])).status_code == 200
    history = (await client.get(f'/api/proyectos/{root}/detalle')).json()['historial']
    import json
    latest = next(h for h in history if h['tarea_id']==root)
    assert json.loads(latest['antes'])['corresponsables'][0]['username'] == 'bruno'
    assert json.loads(latest['despues'])['corresponsables'][0]['username'] == 'carla'
    assert (await update(client,root,corresponsables=[])).status_code == 200
    assert next(t for t in (await client.get('/api/proyectos')).json()['tareas'] if t['id']==root)['corresponsables'] == []


@pytest.mark.anyio
async def test_project_collaborators_validation_and_conflict(client):
    root = await create(client,'Proyecto', responsable_usuario='ana')
    for users in [['desconocido'],['inactivo'],['ana']]:
        assert (await update(client,root,corresponsables=users)).status_code == 422
    child = await create(client,'Hija',root)
    assert (await update(client,child,corresponsables=['bruno'])).status_code == 422
    stale = next(t for t in (await client.get('/api/proyectos')).json()['tareas'] if t['id']==root)['version']
    assert (await update(client,root,corresponsables=['bruno'])).status_code == 200
    assert (await update(client,root,version=stale,corresponsables=['carla'])).status_code == 409
    assert (await update(client,root,parent_id=child)).status_code == 400
    data = (await client.get('/api/proyectos/usuarios')).json()['usuarios']
    assert {u['username'] for u in data} == {'ana','bruno','carla'}


@pytest.mark.anyio
async def test_shared_summary_and_idempotent_migration(client):
    root = await create(client,'Compartido',responsable_usuario='ana',corresponsables=['bruno'])
    today = (await client.get('/api/proyectos')).json()['hoy']
    r = await client.post('/api/proyectos/resumen',json=dict(tareas=[root],desde=today,hasta=today))
    assert r.status_code == 200
    assert 'Ana y Bruno' in r.json()['texto']
    assert r.json()['registros'] == 1
    await p.init_proyectos_db()
    await p.init_proyectos_db()
    task = next(t for t in (await client.get('/api/proyectos')).json()['tareas'] if t['id']==root)
    assert len(task['corresponsables']) == 1
    assert (await update(client,root,responsable='Nombre histórico')).status_code == 200
    task = next(t for t in (await client.get('/api/proyectos')).json()['tareas'] if t['id']==root)
    assert task['responsable_usuario'] is None and task['responsable']=='Nombre histórico'

@pytest.mark.anyio
async def test_brief_summary_omits_imports_old_closures_and_far_milestones(client):
    from datetime import datetime, timedelta
    today = datetime.now(p.ARG_TZ).date()
    root = await create(client,'Activo',inicio=today.isoformat(),fin=(today+timedelta(days=10)).isoformat(),avance=30)
    archived = await create(client,'Histórico cerrado',avance=100)
    future = await create(client,'Lejano',inicio=today.isoformat(),fin=(today+timedelta(days=500)).isoformat(),avance=20)
    await client.post(f'/api/proyectos/{root}/comentarios',json={'texto':'Esperamos validación operativa'})
    await client.post(f'/api/proyectos/{root}/comentarios',json={'texto':'Importación inicial desde Planner (16/11/2026). Campos técnicos y observaciones antiguas.'})
    body=dict(tareas=[root,archived,future],desde=today.isoformat(),hasta=today.isoformat())
    response=await client.post('/api/proyectos/resumen',json=body)
    assert response.status_code==200
    text=response.json()['texto']
    assert 'Esperamos validación operativa' in text
    assert 'Importación inicial' not in text and 'Campos técnicos' not in text
    assert 'Histórico cerrado' not in text
    assert '«Activo» de «Activo»' not in text
    assert 'Lejano' not in text.split('Lo próximo · 7 días')[1].split('Actividad del período')[0]
    assert len(text)<1000
    assert (await update(client,root,avance=100)).status_code==200
    text=(await client.post('/api/proyectos/resumen',json=body)).json()['texto']
    assert 'cierre del proyecto' in text
    assert 'Histórico cerrado' not in text


@pytest.mark.anyio
async def test_summary_rich_text_escapes_user_content_and_matches_plain(client):
    from datetime import datetime
    from html.parser import HTMLParser
    today=datetime.now(p.ARG_TZ).date().isoformat()
    root=await create(client,'Proyecto <b>especial</b> & pruebas',responsable='Ana <img src=x onerror=alert(1)>',avance=30)
    await client.post(f'/api/proyectos/{root}/comentarios',json={'texto':'Pendiente <script>alert(1)</script> & validación.'})
    response=await client.post('/api/proyectos/resumen',json=dict(tareas=[root],desde=today,hasta=today))
    assert response.status_code==200
    data=response.json()
    assert '<strong>' in data['html'] and '<u>' in data['html'] and '<em>' in data['html']
    assert '<img' not in data['html'] and '<script' not in data['html']
    assert '&lt;script&gt;' in data['html'] and '&amp;' in data['html']
    class Reader(HTMLParser):
        def __init__(self):super().__init__();self.parts=[]
        def handle_data(self,text):self.parts.append(text)
        def handle_endtag(self,tag):
            if tag=='p':self.parts.append('\n\n')
    reader=Reader();reader.feed(data['html'])
    assert ''.join(reader.parts).strip()==data['texto']
    assert '.”.' not in data['texto']

@pytest.mark.anyio
async def test_summary_project_names_and_comment_author(client):
    root=await create(client,'Horas Extras',avance=40)
    today=(await client.get('/api/proyectos')).json()['hoy']
    body=dict(tareas=[root],desde=today,hasta=today)
    await client.post(f'/api/proyectos/{root}/comentarios',json={'texto':'Falta validar las pruebas.'},headers={'x-test-user':'bruno'})
    result=(await client.post('/api/proyectos/resumen',json=body)).json()
    assert '«' not in result['texto'] and '»' not in result['texto']
    assert '<strong>Horas Extras</strong>' in result['html']
    assert 'Sobre Horas Extras, Bruno comentó el' in result['texto']
    assert ' a las ' in result['texto']
    assert '<strong>Bruno</strong> comentó el' in result['html']
    assert '· bruno)' not in result['texto']
    await client.post(f'/api/proyectos/{root}/comentarios',json={'texto':'Nueva revisión'},headers={'x-test-user':'cuenta_historica'})
    result=(await client.post('/api/proyectos/resumen',json=body)).json()
    assert 'cuenta_historica comentó el' in result['texto']

@pytest.mark.anyio
async def test_summary_three_blocks_near_dates_and_real_progress(client):
    from datetime import datetime, timedelta
    today = datetime.now(p.ARG_TZ).date()
    day = lambda n: (today + timedelta(days=n)).isoformat()
    root = await create(client, 'Seguimiento')
    current = await create(client, 'Validar IT', root, inicio=day(-2), fin=day(3), avance=20)
    near = await create(client, 'Implementar', root, inicio=day(4), fin=day(6))
    far = await create(client, 'Etapa lejana', root, inicio=day(30), fin=day(40))
    imported = await create(client, 'Cierre cargado', root, avance=100)
    await update(client, current, avance=45)
    result = (await client.post('/api/proyectos/resumen', json=dict(tareas=[root], desde=day(-6), hasta=day(0)))).json()
    text = result['texto']
    assert 'Ahora: Seguimiento: Validar IT (45 %)' in text
    upcoming = text.split('Lo próximo · 7 días:')[1].split('Últimos 7 días:')[0]
    assert 'Implementar' in upcoming and 'Etapa lejana' not in upcoming
    activity = text.split('Últimos 7 días:')[1]
    assert '20 % a 45 %' in activity
    assert 'Cierre cargado' not in activity and 'Etapa lejana' not in activity

@pytest.mark.anyio
async def test_delete_subtask_rollup_and_preserved_audit(client):
    root = await create(client, 'Principal')
    removed = await create(client, 'Quitar', root, avance=100)
    remaining = await create(client, 'Conservar', root, avance=20)
    await client.post(f'/api/proyectos/{removed}/comentarios', json={'texto':'Nota conservada'})
    await client.post(f'/api/proyectos/{removed}/horas', json={'revision':0,'fecha':'2026-11-01','cantidad':2,'comentario':'Trabajo previo'})
    tasks = (await client.get('/api/proyectos')).json()['tareas']
    version = next(t['version'] for t in tasks if t['id']==removed)
    response = await client.request('DELETE', f'/api/proyectos/{removed}', json={'version':version})
    assert response.status_code == 200, response.text
    tasks = (await client.get('/api/proyectos')).json()['tareas']
    assert {t['id'] for t in tasks} == {root, remaining}
    parent = next(t for t in tasks if t['id']==root)
    assert parent['avance']==20 and parent['horas']==0 and parent['ultimo_comentario'] is None
    detail = (await client.get(f'/api/proyectos/{root}/detalle')).json()
    assert any(h['accion']=='eliminar' and h['tarea_id']==removed for h in detail['historial'])
    async with p.connection() as db:
        assert (await (await db.execute('SELECT deleted_at FROM tareas WHERE id=?',(removed,))).fetchone())[0]
        assert (await (await db.execute('SELECT COUNT(*) FROM comentarios WHERE tarea_id=?',(removed,))).fetchone())[0]==1
        assert (await (await db.execute('SELECT COUNT(*) FROM horas WHERE tarea_id=?',(removed,))).fetchone())[0]==1
    assert (await client.post(f'/api/proyectos/{removed}/comentarios',json={'texto':'No modificar eliminada'})).status_code==404
    assert (await client.post(f'/api/proyectos/{removed}/horas',json={'revision':0,'fecha':'2026-11-01','cantidad':1,'comentario':'No'})).status_code==404

@pytest.mark.anyio
async def test_delete_branch_confirmation_conflicts_and_last_child(client):
    root = await create(client, 'Principal')
    stage = await create(client, 'Etapa', root)
    leaf = await create(client, 'Hoja', stage, avance=50)
    tasks = (await client.get('/api/proyectos')).json()['tareas']
    version = next(t['version'] for t in tasks if t['id']==stage)
    assert (await client.request('DELETE',f'/api/proyectos/{root}',json={'version':1})).status_code==400
    assert (await client.request('DELETE',f'/api/proyectos/{stage}',json={'version':version})).status_code==409
    await update(client,leaf,avance=60)
    assert (await client.request('DELETE',f'/api/proyectos/{stage}',json={'version':version,'incluir_subtareas':True})).status_code==409
    tasks = (await client.get('/api/proyectos')).json()['tareas']
    version = next(t['version'] for t in tasks if t['id']==stage)
    response = await client.request('DELETE',f'/api/proyectos/{stage}',json={'version':version,'incluir_subtareas':True})
    assert response.status_code==200 and response.json()['eliminadas']==2
    tasks = (await client.get('/api/proyectos')).json()['tareas']
    assert len(tasks)==1 and tasks[0]['id']==root
    assert tasks[0]['avance']==0 and tasks[0]['estado']=='pendiente'
    assert (await client.get(f'/api/proyectos/{leaf}/detalle')).status_code==404
    assert (await client.request('DELETE',f'/api/proyectos/{stage}',json={'version':version,'incluir_subtareas':True})).status_code==404

@pytest.mark.anyio
async def test_summary_groups_multiple_tasks_under_one_project(client):
    from datetime import datetime, timedelta
    today = datetime.now(p.ARG_TZ).date()
    day = lambda n: (today + timedelta(days=n)).isoformat()
    root = await create(client, 'Proyecto agrupado')
    first = await create(client, 'Primera etapa', root, inicio=day(-2), fin=day(2), avance=20)
    second = await create(client, 'Segunda etapa', root, inicio=day(-2), fin=day(3), avance=30)
    await update(client, first, avance=50)
    await update(client, second, avance=60)
    text = (await client.post('/api/proyectos/resumen', json=dict(tareas=[root], desde=day(-6), hasta=day(0)))).json()['texto']
    now = text.split('Ahora:')[1].split('Lo próximo')[0]
    upcoming = text.split('Lo próximo · 7 días:')[1].split('Últimos 7 días:')[0]
    activity = text.split('Últimos 7 días:')[1]
    for block in (now, upcoming, activity):
        assert block.count('Proyecto agrupado') == 1
        assert 'Primera etapa' in block and 'Segunda etapa' in block
    await update(client, root, estado='cerrada')
    text = (await client.post('/api/proyectos/resumen', json=dict(tareas=[root], desde=day(-6), hasta=day(0)))).json()['texto']
    assert 'cierre de 2 tareas' in text and 'cierre de 3 tareas' not in text
