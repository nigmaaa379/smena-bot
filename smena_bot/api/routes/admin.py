"""Администрирование: проверка компаний, блокировки, выплаты, статистика. Только ADMIN_IDS."""
from __future__ import annotations

from aiohttp import web

from ...services.errors import DomainError
from ..context import ctx
from ..guards import require_admin
from ..parsing import path_id, query_int
from ..responses import ApiError, ok
from ..escrow_views import run_payouts
from ..parsing import Fields, read_json
from ..serializers import admin_dispute_json, admin_payout_json, admin_user_json, stats_json

routes = web.RouteTableDef()


@routes.get("/api/v1/admin/stats")
async def stats(request: web.Request) -> web.Response:
    require_admin(request)
    c = ctx(request)
    data = stats_json(await c.services.stats.overview())
    data["disputes_open"] = await c.services.escrow.open_disputes_count()
    return ok(data)


@routes.get("/api/v1/admin/employers")
async def pending_employers(request: web.Request) -> web.Response:
    require_admin(request)
    if request.query.get("status", "pending") != "pending":
        raise ApiError(400, "invalid_query", "Поддерживается только status=pending.")
    c = ctx(request)
    users = await c.services.users.list_unverified_employers()
    return ok([admin_user_json(u, await c.services.companies.get(u.id), c.tz) for u in users])


async def _admin_user(c, user) -> dict:
    return admin_user_json(user, await c.services.companies.get(user.id) if user.is_employer else None, c.tz)


async def _pending_employer(request: web.Request):
    user = await ctx(request).services.users.require(path_id(request))
    if not user.is_employer:
        raise DomainError("Пользователь не работодатель.")
    return user


@routes.post("/api/v1/admin/employers/{id}/verify")
async def verify(request: web.Request) -> web.Response:
    require_admin(request)
    c = ctx(request)
    employer = await c.services.users.verify_employer((await _pending_employer(request)).id)
    c.notify(c.notifier.employer_reviewed(employer, True))
    return ok(await _admin_user(c, employer))


@routes.post("/api/v1/admin/employers/{id}/reject")
async def reject(request: web.Request) -> web.Response:
    require_admin(request)
    c = ctx(request)
    employer = await c.services.users.set_blocked((await _pending_employer(request)).id, True)
    c.notify(c.notifier.employer_reviewed(employer, False))
    return ok(await _admin_user(c, employer))


@routes.post("/api/v1/admin/users/{id}/block")
async def block(request: web.Request) -> web.Response:
    admin_id = require_admin(request)
    user_id = path_id(request)
    if user_id == admin_id:
        raise DomainError("Нельзя заблокировать себя.")
    c = ctx(request)
    return ok(await _admin_user(c, await c.services.users.set_blocked(user_id, True)))


@routes.post("/api/v1/admin/users/{id}/unblock")
async def unblock(request: web.Request) -> web.Response:
    require_admin(request)
    c = ctx(request)
    return ok(await _admin_user(c, await c.services.users.set_blocked(path_id(request), False)))


@routes.get("/api/v1/admin/payouts")
async def pending_payouts(request: web.Request) -> web.Response:
    require_admin(request)
    c = ctx(request)
    if request.query.get("status", "pending") != "pending":
        raise ApiError(400, "invalid_query", "Поддерживается только status=pending.")
    limit = query_int(request, "limit", default=50, min_value=1, max_value=200)
    views = await c.services.payouts.list_pending(limit=limit)
    count, total = await c.services.payouts.pending_summary()
    return ok([admin_payout_json(v, c.tz) for v in views], meta={"count": count, "total": total})


@routes.post("/api/v1/admin/payouts/{id}/mark-paid")
async def mark_paid(request: web.Request) -> web.Response:
    admin_id = require_admin(request)
    c = ctx(request)
    view = await c.services.payouts.mark_paid(admin_id, path_id(request))
    c.notify(c.notifier.payout_paid(view))
    return ok(admin_payout_json(view, c.tz))


DISPUTE_SCOPES = ("open", "resolved", "all")


@routes.get("/api/v1/admin/disputes")
async def disputes(request: web.Request) -> web.Response:
    require_admin(request)
    c = ctx(request)
    status = request.query.get("status", "open")
    if status not in DISPUTE_SCOPES:
        raise ApiError(400, "invalid_query", "Параметр status: open, resolved или all.")
    limit = query_int(request, "limit", default=50, min_value=1, max_value=200)
    views = await c.services.escrow.list_disputes(status, limit=limit)
    return ok([admin_dispute_json(v, c.tz) for v in views],
              meta={"open": await c.services.escrow.open_disputes_count()})


@routes.post("/api/v1/admin/disputes/{id}/resolve")
async def resolve_dispute(request: web.Request) -> web.Response:
    """Решение спора: worker_amount — сколько получает исполнитель (0…оплата смены)."""
    admin_id = require_admin(request)
    c = ctx(request)
    fields = Fields(await read_json(request))
    amount = fields.integer("worker_amount", min_value=0, max_value=1_000_000)
    comment = fields.string("comment", max_len=1000)
    fields.check()
    view = await c.services.escrow.resolve_dispute(admin_id, path_id(request), amount, comment)
    c.notify(c.notifier.dispute_resolved(view))
    if c.services.escrow.enabled:
        c.notify(run_payouts(c, view.booking.id))
    return ok(admin_dispute_json(view, c.tz))
