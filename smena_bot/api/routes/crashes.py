"""Отчёты о падениях приложений: приём от устройств и разбор администраторами."""
from __future__ import annotations

from aiohttp import web

from ...services.crashes import KINDS, PLATFORMS, STATUSES, CrashReport, InvalidCrash
from ..context import PRINCIPAL, ctx
from ..guards import require_admin
from ..middlewares import client_ip
from ..parsing import Fields, path_id, query_int, read_json
from ..responses import ApiError, created, ok
from ..serializers import iso

routes = web.RouteTableDef()


def crash_json(c, crash: CrashReport, *, full: bool = False) -> dict:
    data = {
        "id": crash.id,
        "platform": crash.platform,
        "kind": crash.kind,
        "kind_title": crash.kind_title,
        "title": crash.title,
        "message": crash.message[:300] if not full else crash.message,
        "app_version": crash.app_version,
        "first_version": crash.first_version,
        "os_version": crash.os_version,
        "device": crash.device,
        "count": crash.count,
        "status": crash.status,
        "first_seen": iso(crash.first_seen, c.tz),
        "last_seen": iso(crash.last_seen, c.tz),
    }
    if full:
        data["stack"] = crash.stack
        data["user_id"] = crash.user_id
        data["signature"] = crash.signature
    return data


def _text(body: dict, name: str) -> str:
    value = body.get(name)
    return value if isinstance(value, str) else ""


@routes.post("/api/v1/crashes")
async def report_crash(request: web.Request) -> web.Response:
    """Приложение отправляет сохранённый отчёт при следующем запуске. Вход не обязателен."""
    c = ctx(request)
    if not c.crash_limiter.hit(f"crash:{client_ip(request)}").allowed:
        raise ApiError(429, "rate_limited", "Слишком много отчётов. Подождите немного.")
    body = await read_json(request)
    who = request.get(PRINCIPAL)
    try:
        crash, fresh = await c.services.crashes.record(
            platform=_text(body, "platform"), kind=_text(body, "kind") or "crash", title=_text(body, "title"),
            message=_text(body, "message"), stack=_text(body, "stack"), app_version=_text(body, "app_version"),
            os_version=_text(body, "os_version"), device=_text(body, "device"),
            user_id=who.user_id if who else None)
    except InvalidCrash as err:
        raise ApiError(422, "validation_failed", err.message)
    return created({"id": crash.id, "new": fresh})


@routes.get("/api/v1/admin/crashes")
async def admin_crashes(request: web.Request) -> web.Response:
    require_admin(request)
    c = ctx(request)
    status = request.query.get("status") or None
    platform = request.query.get("platform") or None
    if status and status not in STATUSES or platform and platform not in PLATFORMS:
        raise ApiError(400, "invalid_query", "status: new|resolved|ignored, platform: ios|android.")
    limit = query_int(request, "limit", default=50, min_value=1, max_value=200)
    offset = query_int(request, "offset", default=0, min_value=0, max_value=100_000)
    items, total = await c.services.crashes.list(status=status, platform=platform, limit=limit, offset=offset)
    return ok([crash_json(c, x) for x in items], meta={"total": total, "kinds": list(KINDS)})


@routes.get("/api/v1/admin/crashes/{id}")
async def admin_crash(request: web.Request) -> web.Response:
    require_admin(request)
    c = ctx(request)
    return ok(crash_json(c, await c.services.crashes.get(path_id(request)), full=True))


@routes.post("/api/v1/admin/crashes/{id}")
async def admin_crash_status(request: web.Request) -> web.Response:
    """Отметить падение исправленным (вернётся в новой версии — откроется снова) или игнорировать."""
    require_admin(request)
    c = ctx(request)
    fields = Fields(await read_json(request))
    status = fields.string("status", max_len=20)
    if status and status not in STATUSES:
        fields.fail("status", "new, resolved или ignored.")
    fields.check()
    return ok(crash_json(c, await c.services.crashes.set_status(path_id(request), status), full=True))
