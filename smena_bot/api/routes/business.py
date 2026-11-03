"""Бизнес-модель в API: тарифы компании, своя команда, перевод в штат, уровни и мгновенные выплаты."""
from __future__ import annotations

from aiohttp import web

from ...services import pricing
from ...services.wallet import balance_of
from ..context import ctx
from ..guards import current_employer, current_worker
from ..parsing import Fields, path_id, read_json
from ..responses import ok
from ..serializers import (level_json, member_json, subscription_json, tariff_json, transfer_json,
                           worker_team_json)

routes = web.RouteTableDef()


# --- тарифы -------------------------------------------------------------------------------
async def _tariffs(request: web.Request, employer, charged: int | None = None) -> dict:
    c = ctx(request)
    settings = c.services.settings
    data = {
        "enabled": settings.tariffs_enabled,
        "vat_pct": settings.vat_pct,
        "new_pair_shifts": pricing.NEW_PAIR_SHIFTS,
        "free_hire_hours": pricing.FREE_HIRE_HOURS,
        "period_days": pricing.PERIOD_DAYS,
        "tariffs": [tariff_json(t, settings.vat_pct) for t in pricing.TARIFFS.values()],
        "extras": {"instant_payout_pct": pricing.INSTANT_PAYOUT_PCT, "urgent_fee": pricing.URGENT_FEE,
                   "insurance_fee": pricing.INSURANCE_FEE},
        "current": subscription_json(c.services.billing.subscription(employer), c.tz),
        "balance": await balance_of(c.services.db, employer.id),
        "autopay": autopay_json(await c.services.billing.autopay(employer)),
    }
    if charged is not None:
        data["charged"] = charged
    return data


@routes.get("/api/v1/tariffs")
async def tariffs(request: web.Request) -> web.Response:
    return ok(await _tariffs(request, await current_employer(request)))


def _choice(fields: Fields) -> tuple[str, int]:
    code = fields.string("tariff", max_len=20)
    points = fields.integer("points", min_value=1, max_value=100, required=False) or 1
    fields.check()
    return code, points


@routes.post("/api/v1/tariffs/preview")
async def tariff_preview(request: web.Request) -> web.Response:
    """Сколько спишется с баланса при переходе (с НДС, с зачётом остатка текущего периода)."""
    c = ctx(request)
    employer = await current_employer(request)
    code, points = _choice(Fields(await read_json(request)))
    charge = await c.services.billing.preview(employer.id, code, points)
    return ok({"tariff": code, "points": points, "charge": charge,
               "balance": await balance_of(c.services.db, employer.id)})


def autopay_json(autopay) -> dict:
    card = autopay.card
    return {
        "available": autopay.available,    # тарифы и оплата картой подключены на сервере
        "enabled": autopay.enabled,
        "card": {"id": card.id, "title": card.title} if card else None,
        # Порядок списания в конце периода — для подсказки в приложении.
        "order": "balance_then_card",
    }


@routes.post("/api/v1/tariffs/autopay")
async def set_autopay(request: web.Request) -> web.Response:
    """Автопродление тарифа с привязанной карты: если на балансе не хватает — спишем с карты."""
    c = ctx(request)
    employer = await current_employer(request)
    fields = Fields(await read_json(request))
    enabled = fields.boolean("enabled")
    method_id = fields.integer("method_id", min_value=1, max_value=2**53, required=False)
    fields.check()
    await c.services.billing.set_autopay(employer.id, bool(enabled), method_id)
    return ok(await _tariffs(request, await c.services.users.require(employer.id)))


@routes.post("/api/v1/tariff")
async def change_tariff(request: web.Request) -> web.Response:
    c = ctx(request)
    employer = await current_employer(request)
    code, points = _choice(Fields(await read_json(request)))
    _, charged = await c.services.billing.change(employer.id, code, points)
    return ok(await _tariffs(request, await c.services.users.require(employer.id), charged))


# --- своя команда (компания) ----------------------------------------------------------------
async def _team(request: web.Request, employer) -> dict:
    c = ctx(request)
    team = c.services.team
    code = await team.code(employer.id)
    members = await team.members(employer.id)
    sub = c.services.billing.subscription(employer)
    return {
        "code": code,
        "invite_url": team.invite_link(code, c.bot_username or None),
        "team_pct": sub.tariff.team_pct if c.services.settings.tariffs_enabled else None,
        "new_pct": sub.tariff.new_pct if c.services.settings.tariffs_enabled else None,
        "members": [member_json(v, c.tz, level=(await team.level(v.worker)).code) for v in members],
    }


@routes.get("/api/v1/team")
async def my_team(request: web.Request) -> web.Response:
    return ok(await _team(request, await current_employer(request)))


@routes.post("/api/v1/team/code")
async def new_code(request: web.Request) -> web.Response:
    """Новый код приглашения: старый перестаёт работать (например, утёк в общий чат)."""
    c = ctx(request)
    employer = await current_employer(request)
    await c.services.team.code(employer.id, regenerate=True)
    return ok(await _team(request, await c.services.users.require(employer.id)))


@routes.delete("/api/v1/team/{id}")
async def remove_member(request: web.Request) -> web.Response:
    c = ctx(request)
    employer = await current_employer(request)
    await c.services.team.remove(employer.id, path_id(request))
    return ok(await _team(request, employer))


@routes.post("/api/v1/team/{id}/hire")
async def offer_hire(request: web.Request) -> web.Response:
    c = ctx(request)
    employer = await current_employer(request)
    fields = Fields(await read_json(request))
    message = fields.string("message", required=False, max_len=500)
    fields.check()
    transfer = await c.services.team.offer_hire(employer.id, path_id(request), message)
    c.notify(c.notifier.hire_offered(transfer, employer))
    return ok(transfer_json(transfer, c.tz, employer=employer,
                            worker=await c.services.users.get(transfer.worker_id)))


@routes.post("/api/v1/hire-offers/{id}/cancel")
async def cancel_hire(request: web.Request) -> web.Response:
    c = ctx(request)
    employer = await current_employer(request)
    transfer = await c.services.team.cancel_hire(employer.id, path_id(request))
    return ok(transfer_json(transfer, c.tz, employer=employer))


# --- команды и предложения (исполнитель) ------------------------------------------------------
@routes.get("/api/v1/teams")
async def my_teams(request: web.Request) -> web.Response:
    c = ctx(request)
    worker = await current_worker(request)
    return ok([worker_team_json(v, c.tz) for v in await c.services.team.teams_of(worker.id)])


@routes.post("/api/v1/teams/join")
async def join_team(request: web.Request) -> web.Response:
    c = ctx(request)
    worker = await current_worker(request)
    fields = Fields(await read_json(request))
    code = fields.string("code", max_len=40)
    fields.check()
    member, employer = await c.services.team.join(worker.id, code)
    c.notify(c.notifier.team_joined(worker, employer))
    return ok({"employer": {"id": employer.id, "name": employer.display_name}, "source": member.source,
               "teams": [worker_team_json(v, c.tz) for v in await c.services.team.teams_of(worker.id)]})


@routes.delete("/api/v1/teams/{id}")
async def leave_team(request: web.Request) -> web.Response:
    c = ctx(request)
    worker = await current_worker(request)
    await c.services.team.leave(worker.id, path_id(request))
    return ok([worker_team_json(v, c.tz) for v in await c.services.team.teams_of(worker.id)])


@routes.get("/api/v1/hire-offers")
async def hire_offers(request: web.Request) -> web.Response:
    c = ctx(request)
    worker = await current_worker(request)
    return ok([transfer_json(t, c.tz, employer=e) for t, e in await c.services.team.offers_for_worker(worker.id)])


async def _decide(request: web.Request, accept: bool) -> web.Response:
    c = ctx(request)
    worker = await current_worker(request)
    transfer = await c.services.team.decide_hire(worker.id, path_id(request), accept)
    c.notify(c.notifier.hire_decided(transfer, worker))
    employer = await c.services.users.get(transfer.employer_id)
    return ok(transfer_json(transfer, c.tz, employer=employer))


@routes.post("/api/v1/hire-offers/{id}/accept")
async def accept_hire(request: web.Request) -> web.Response:
    return await _decide(request, True)


@routes.post("/api/v1/hire-offers/{id}/decline")
async def decline_hire(request: web.Request) -> web.Response:
    return await _decide(request, False)


# --- уровень и мгновенные выплаты ----------------------------------------------------------
@routes.get("/api/v1/me/level")
async def my_level(request: web.Request) -> web.Response:
    c = ctx(request)
    worker = await current_worker(request)
    return ok(level_json(await c.services.team.level(worker)))


@routes.post("/api/v1/payouts/{id}/instant")
async def instant_payout(request: web.Request) -> web.Response:
    """«Получить сейчас»: 1% (для «Надёжных» бесплатно), выплата уходит сразу."""
    from ..escrow_views import run_payouts
    from ..serializers import payout_json

    c = ctx(request)
    worker = await current_worker(request)
    payout_id = path_id(request)
    await c.services.team.make_instant(worker.id, payout_id)
    view = await c.services.payouts.get(payout_id)
    if c.services.escrow.enabled:
        await run_payouts(c, view.payout.booking_id)
        view = await c.services.payouts.get(payout_id)
    return ok(payout_json(view, c.tz))
