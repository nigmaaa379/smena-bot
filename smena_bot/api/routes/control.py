"""Центр контроля: находки автоматических проверок, метрики и веб-админка /admin. Только ADMIN_IDS."""
from __future__ import annotations

from pathlib import Path

from aiohttp import web

from ...services.control import CATEGORIES, SEVERITIES
from ..context import ctx
from ..guards import require_admin
from ..parsing import Fields, path_id, query_int, read_json
from ..responses import ApiError, ok

routes = web.RouteTableDef()

STATIC = Path(__file__).resolve().parent.parent / "static" / "admin"
STATIC_FILES = {"app.js": "application/javascript", "app.css": "text/css"}
ADMIN_CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; "
             "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
FINDING_SCOPES = ("open", "ignored", "resolved", "all")
ACTIONS = {"resolve": "resolved", "ignore": "ignored", "reopen": "open"}


def _report_json(report) -> dict:
    return {"started_at": report.started_at.isoformat(), "finished_at": report.finished_at.isoformat(),
            "total": report.total, "new": report.new, "resolved": report.resolved, "failed": list(report.failed)}


@routes.get("/api/v1/admin/control")
async def overview(request: web.Request) -> web.Response:
    require_admin(request)
    control = ctx(request).services.control
    return ok({"summary": await control.summary(), "kpi": await control.kpis(), "last_run": await control.last_run(),
               "rules": control.rules(), "limits": control.limits_json(), "categories": CATEGORIES})


@routes.get("/api/v1/admin/control/findings")
async def findings(request: web.Request) -> web.Response:
    require_admin(request)
    q = request.query
    status = q.get("status", "open")
    severity = q.get("severity") or None
    category = q.get("category") or None
    if status not in FINDING_SCOPES:
        raise ApiError(400, "invalid_query", "Параметр status: open, ignored, resolved или all.")
    if severity is not None and severity not in SEVERITIES:
        raise ApiError(400, "invalid_query", "Параметр severity: critical, warning или info.")
    if category is not None and category not in CATEGORIES:
        raise ApiError(400, "invalid_query", "Неизвестная категория.")
    limit = query_int(request, "limit", default=100, min_value=1, max_value=500)
    offset = query_int(request, "offset", default=0, min_value=0, max_value=1_000_000)
    items, total = await ctx(request).services.control.list_findings(
        status=status, severity=severity, category=category, code=q.get("code") or None, limit=limit, offset=offset)
    return ok(items, meta={"total": total, "limit": limit, "offset": offset})


@routes.post("/api/v1/admin/control/run")
async def run(request: web.Request) -> web.Response:
    require_admin(request)
    control = ctx(request).services.control
    report = await control.run()
    return ok({"report": _report_json(report), "summary": await control.summary()})


@routes.post("/api/v1/admin/control/findings/{id}/{action}")
async def change(request: web.Request) -> web.Response:
    admin_id = require_admin(request)
    action = request.match_info["action"]
    if action not in ACTIONS:
        raise ApiError(404, "not_found", "Не найдено.")
    fields = Fields(await read_json(request) if request.body_exists else {})
    note = fields.string("note", required=False, max_len=500)
    fields.check()
    return ok(await ctx(request).services.control.set_status(admin_id, path_id(request), ACTIONS[action], note))


# --- веб-админка: статика без токена, данные — через API с токеном администратора -------------------

def _static(name: str, content_type: str) -> web.Response:
    return web.Response(body=(STATIC / name).read_bytes(), content_type=content_type, charset="utf-8",
                        headers={"Content-Security-Policy": ADMIN_CSP})


@routes.get("/admin")
async def admin_page(request: web.Request) -> web.Response:
    return _static("index.html", "text/html")


@routes.get("/admin/{name}")
async def admin_asset(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    if name == "":
        return _static("index.html", "text/html")
    if name not in STATIC_FILES:
        raise ApiError(404, "not_found", "Не найдено.")
    return _static(name, STATIC_FILES[name])
