"""Resumen de equipo basado en registros; no infiere actividad no documentada."""
from datetime import date, datetime, timezone, timedelta
import json
import re
from html import escape

ARG_TZ = timezone(timedelta(hours=-3))
MONTHS = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre")


def percent(value):
    return f"{value:.1f}".rstrip("0").rstrip(".").replace(".", ",") + " %"


def human_date(value):
    d = date.fromisoformat(value) if isinstance(value, str) else value
    return f"{d.day} de {MONTHS[d.month-1]} de {d.year}"


def enumerated(values, limit=4):
    shown = list(dict.fromkeys(values))
    extra = len(shown) - limit
    shown = shown[:limit]
    if extra > 0:
        shown.append(f"{extra} más")
    return ", ".join(shown[:-1]) + " y " + shown[-1] if len(shown) > 1 else shown[0] if shown else ""


def build_team_summary(items, order, selected_ids, history, comments, since, until, today, group="proyecto", formatted=False, user_names=None):
    user_names = user_names or {}

    def styled(value, tag=None):
        text = escape(str(value)) if formatted else str(value)
        return f"<{tag}>{text}</{tag}>" if formatted and tag else text

    def finish(paragraphs):
        return "".join(f"<p>{p}</p>" for p in paragraphs) if formatted else "\n\n".join(paragraphs)

    requested = set(selected_ids)
    # Los resúmenes no repiten a sus descendientes ya seleccionados.
    selected = set(requested)
    for task_id in requested:
        parent = items[task_id]["parent_id"]
        while parent is not None:
            selected.discard(parent)
            parent = items[parent]["parent_id"]
    if not selected:
        return finish(["No hay proyectos o tareas que coincidan con los filtros seleccionados."]), 0
    roots, covered = {}, {}
    for task_id in reversed(order):
        parent = items[task_id]["parent_id"]
        roots[task_id] = roots[parent] if parent is not None else task_id
        covered[task_id] = task_id if task_id in selected else covered.get(parent)
    groups = {}
    for task_id in sorted(selected):
        t = items[task_id]
        root = items[roots[task_id]]
        # Una fila raíz no se presenta como una tarea ejecutada por su líder.
        key = enumerated([root["responsable"]] + [u["nombre"] for u in root.get("corresponsables", [])], 31) if group == "proyecto" or t["parent_id"] is None else t["responsable"]
        groups.setdefault(key, []).append(t)
    activity = {i: [] for i in selected}
    notes = {i: [] for i in selected}
    for row in history:
        target = covered.get(row["tarea_id"])
        if target is not None:
            activity[target].append(row)
    for row in comments:
        target = covered.get(row["tarea_id"])
        if target is not None:
            notes[target].append(row)
    def is_open(t):
        return t["estado"] not in {"cerrada", "cerrado", "cancelada", "cancelado"}

    def operational_note(note):
        # Los comentarios de importación contienen metadatos y observaciones históricas.
        # No representan novedades operativas del período seleccionado.
        return not note["texto"].lstrip().casefold().startswith("importación inicial desde planner")

    def closed_in_period(event):
        if event.get("accion") not in {"editar", "cerrar_desde_madre"}:
            return False
        try:
            before = json.loads(event.get("antes") or "{}")
            after = json.loads(event.get("despues") or "{}")
            return before.get("estado") != "cerrada" and after.get("estado") == "cerrada"
        except (ValueError, TypeError):
            return False

    period = since.strftime("%d/%m/%Y") if since == until else f"{since:%d/%m} al {until:%d/%m/%Y}"
    paragraphs = [f"{styled('Resumen del equipo', 'strong')} · Al {today:%d/%m/%Y} · Actividad del {period}."]
    children = {t["parent_id"] for t in items.values() if t["parent_id"] is not None}
    displayed = 0
    horizon = (today + timedelta(days=7)).isoformat()

    def progress_event(event):
        # Crear una tarea, importar datos o ajustar fechas no acredita ejecución.
        if event.get("accion") not in {"editar", "cerrar_desde_madre"}:
            return None
        try:
            before = json.loads(event.get("antes") or "{}")
            after = json.loads(event.get("despues") or "{}")
            old, new = float(before.get("avance", 0)), float(after.get("avance", 0))
            if new > old:
                return f"{styled(items[event['tarea_id']]['nombre'], 'strong')} pasó de {percent(old)} a {percent(new)}"
        except (ValueError, TypeError):
            pass
        return None

    def by_project(entries, limit=3):
        """Un nombre por proyecto en cada bloque, con sus tareas como contexto."""
        grouped = {}
        for task, text in entries:
            grouped.setdefault(roots[task["id"]], []).append((task, text))
        phrases = []
        for root_id, values in list(grouped.items())[:limit]:
            project = styled(items[root_id]["nombre"], "strong")
            # Una raíz que también sea hoja ya aporta su nombre en el prefijo.
            descriptions = [text for task, text in values[:3]]
            phrases.append(f"{project}: " + enumerated(descriptions, 3))
        if len(grouped) > limit:
            phrases.append(f"otros {len(grouped)-limit} proyectos")
        return "; ".join(phrases)

    for owner, tasks in sorted(groups.items(), key=lambda x: x[0].casefold()):
        ids = {t["id"] for t in tasks}
        scope = [t for i, t in items.items() if covered.get(i) in ids]
        leaves = [t for t in scope if t["id"] not in children]
        active = [t for t in leaves if is_open(t)]
        events = [event for t in tasks for event in activity[t["id"]]]
        recent = sorted([note for t in tasks for note in notes[t["id"]] if operational_note(note)], key=lambda n: (n["created_at"], n["id"]), reverse=True)
        closed_ids = {event["tarea_id"] for event in events if closed_in_period(event)}
        advances = {}
        for event in events:
            change = progress_event(event)
            if change and event["tarea_id"] not in children:
                advances[event["tarea_id"]] = change
        if not active and not closed_ids and not advances and not recent:
            continue
        paragraphs.append(styled(owner, "strong"))
        working = sorted([t for t in active if t["estado"] == "en_curso" or t["avance"] > 0 or t.get("inicio_real")], key=lambda t: (t["fin"], t["id"]))
        current = [(t, f"{styled(t['nombre'], 'strong')} ({percent(t['avance'])})" if t["parent_id"] is not None else f"en curso ({percent(t['avance'])})") for t in working]
        now = by_project(current) + "." if current else "No hay tareas en curso registradas."
        paragraphs.append(styled("Ahora", "u") + ": " + now)
        upcoming = []
        for t in active:
            for field, verb in (("inicio", "inicio"), ("fin", "cierre")):
                if today.isoformat() <= t[field] <= horizon and (field == "fin" or t not in working):
                    upcoming.append((t[field], t["id"], verb, t))
        upcoming.sort(key=lambda entry: entry[:3])
        seen, milestones = set(), []
        for when, task_id, verb, t in upcoming:
            if task_id in seen:
                continue
            seen.add(task_id)
            milestones.append((t, f"{styled(t['nombre'], 'strong')} ({verb} previsto el {date.fromisoformat(when):%d/%m})" if t["parent_id"] is not None else f"{verb} previsto el {date.fromisoformat(when):%d/%m}"))
            if len(milestones) == 3:
                break
        paragraphs.append(styled("Lo próximo · 7 días", "u") + ": " + (by_project(milestones) + "." if milestones else "No hay inicios ni cierres planificados para los próximos 7 días."))
        done = []
        # Contar hojas cerradas; cerrar una madre y sus hijas no duplica el trabajo.
        closed_ids = {i for i in closed_ids if i not in children}
        completed_projects = {}
        for task_id in sorted(closed_ids):
            completed_projects.setdefault(roots[task_id], []).append(task_id)
        progress_projects = {}
        for task_id, text in advances.items():
            if task_id not in closed_ids:
                progress_projects.setdefault(roots[task_id], []).append(text)
        for root_id in dict.fromkeys([*completed_projects, *progress_projects]):
            updates = []
            count = len(completed_projects.get(root_id, []))
            if count:
                if root_id in closed_ids:
                    updates.append("se registró el cierre del proyecto")
                else:
                    updates.append(f"se registró el cierre de {count} {'tarea' if count == 1 else 'tareas'}")
            changes = progress_projects.get(root_id, [])
            if changes:
                updates.append(enumerated(changes[:2], 2))
            done.append(f"{styled(items[root_id]['nombre'], 'strong')}: " + "; ".join(updates) + ".")
        if recent:
            note = recent[0]
            when = datetime.fromisoformat(note["created_at"])
            when = (when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when).astimezone(ARG_TZ)
            comment = re.sub(r"\s+", " ", note["texto"]).strip()
            if len(comment) > 160:
                comment = comment[:157].rsplit(" ", 1)[0] + "…"
            author = user_names.get(note["usuario"].casefold(), note["usuario"])
            comment_date = when.strftime("%d/%m" if when.year == today.year else "%d/%m/%Y")
            done.append(f"Sobre {styled(items[note['tarea_id']]['nombre'], 'strong')}, {styled(author, 'strong')} comentó el {comment_date} a las {when:%H:%M}: “{styled(comment, 'em')}”" + ("" if comment.endswith((".", "!", "?", "…")) else "."))
        label = "Últimos 7 días" if (until - since).days == 6 and until == today else "Actividad del período"
        paragraphs.append(styled(label, "u") + ": " + (" ".join(done) if done else "No se registraron avances, cierres ni comentarios operativos."))
        displayed += 1
    if not displayed:
        paragraphs.append("No hay tareas en curso ni actividad operativa registrada con estos filtros.")
    return finish(paragraphs), len(selected)
