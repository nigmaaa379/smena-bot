"""Безопасная сделка: оплата смены работодателем, уведомления провайдера, споры по записям."""
from __future__ import annotations

import logging

from aiohttp import web

from ..context import ctx
from ..escrow_views import announce_funded, booking_extras
from ..guards import current_employer, current_user
from ..parsing import Fields, path_id, read_json
from ..responses import created, ok
from ..serializers import dispute_json, funding_json, shift_json

log = logging.getLogger(__name__)
routes = web.RouteTableDef()


def _funding_response(c, funding, employer) -> dict:
    data = funding_json(funding, c.tz)
    data["shift"] = shift_json(funding.shift, c.tz, employer=employer, owner=True)
    return data


@routes.get("/api/v1/shifts/{id}/funding")
async def funding_status(request: web.Request) -> web.Response:
    """Статус оплаты; приложение опрашивает его, пока работодатель платит в браузере."""
    c = ctx(request)
    employer = await current_employer(request)
    funding, became_funded = await c.services.escrow.refresh_funding(employer.id, path_id(request))
    if became_funded:
        c.notify(announce_funded(c, funding.shift))
    return ok(_funding_response(c, funding, employer))


@routes.post("/api/v1/shifts/{id}/funding")
async def start_funding(request: web.Request) -> web.Response:
    """Создать оплату смены. source: checkout (страница оплаты, по умолчанию), card (сохранённая карта,
    method_id) или balance (баланс компании). Если нужна страница оплаты — в ответе confirmation_url."""
    c = ctx(request)
    employer = await current_employer(request)
    fields = Fields(await read_json(request))
    source = fields.string("source", required=False, max_len=20, default="checkout") or "checkout"
    if source not in ("checkout", "card", "balance"):
        fields.fail("source", "checkout, card или balance.")
    method_id = fields.integer("method_id", min_value=1, max_value=2**31, required=source == "card")
    fields.check()
    funding, became_funded = await c.services.escrow.start_funding(
        employer.id, path_id(request), source=source, method_id=method_id)
    if became_funded:
        c.notify(announce_funded(c, funding.shift))
    return created(_funding_response(c, funding, employer))


@routes.post("/api/v1/payments/webhook")
async def payment_webhook(request: web.Request) -> web.Response:
    """HTTP-уведомления ЮKassa. Тело недоверенное: статус платежа перепроверяется запросом к API
    провайдера, поэтому поддельное уведомление ничего не меняет. Ответ всегда 200."""
    c = ctx(request)
    try:
        body = await read_json(request)
    except Exception:
        return ok({"received": True})
    obj = body.get("object") if isinstance(body.get("object"), dict) else {}
    payment_id = obj.get("id") if isinstance(obj.get("id"), str) else ""
    event = body.get("event") if isinstance(body.get("event"), str) else ""
    if event.startswith("payment.") and 0 < len(payment_id) <= 64:
        shift = await c.services.escrow.handle_webhook(payment_id)
        if shift is not None:
            c.notify(announce_funded(c, shift))
    return ok({"received": True})


@routes.post("/api/v1/bookings/{id}/dispute")
async def open_dispute(request: web.Request) -> web.Response:
    """Спор по записи: деньги замораживаются до решения поддержки НаСмену."""
    c = ctx(request)
    user = await current_user(request)
    fields = Fields(await read_json(request))
    reason = fields.string("reason", max_len=40)
    comment = fields.string("comment", max_len=1000)
    fields.check()
    view = await c.services.escrow.open_dispute(user.id, path_id(request), reason, comment)
    c.notify(c.notifier.dispute_opened(view))
    role = "worker" if user.is_worker else "employer"
    extras = await booking_extras(c, view.booking, view.shift, role)
    return created({"dispute": dispute_json(view.dispute, c.tz), "escrow": extras["escrow"],
                    "can_dispute": extras["can_dispute"],
                    "booking_id": view.booking.id, "booking_status": view.booking.status})
