"""Записи на смены: запись и отмена, отметки на месте, подтверждение, невыход, оценки, заработок."""
from __future__ import annotations

import re

from aiohttp import web

from ...models import Booking
from ..context import ApiContext, ctx
from ..escrow_views import booking_extras, run_payouts
from ..guards import current_employer, current_user, current_worker
from ..parsing import Fields, path_id, query_int, read_json
from ..responses import ApiError, created, ok
from ..serializers import booking_json, earnings_json

routes = web.RouteTableDef()

CODE = re.compile(r"^\d{4}$")
SCOPES = ("active", "all")
RECENT_PAYOUTS = 20


async def _view(c: ApiContext, booking: Booking, worker_id: int) -> dict:
    """Запись глазами исполнителя: смена, работодатель, телефон для связи, отметка об оценке."""
    shift = await c.services.shifts.require(booking.shift_id)
    employer = await c.services.users.get(shift.employer_id)
    rated = await c.services.ratings.has_rated(worker_id, booking.id)
    contact = await c.services.team.contacts_open(shift.employer_id, worker_id, shift)
    return booking_json(booking, shift, c.tz, c.services.settings, employer=employer, contact=contact, rated=rated,
                        **await booking_extras(c, booking, shift, "worker"))


async def _employer_view(c: ApiContext, booking: Booking, employer_id: int) -> dict:
    shift = await c.services.shifts.require(booking.shift_id)
    rated = await c.services.ratings.has_rated(employer_id, booking.id)
    return booking_json(booking, shift, c.tz, c.services.settings, rated=rated,
                        **await booking_extras(c, booking, shift, "employer"))


@routes.post("/api/v1/shifts/{id}/bookings")
async def book(request: web.Request) -> web.Response:
    c = ctx(request)
    worker = await current_worker(request)
    await c.services.documents.require_offer(worker.id)
    booking = await c.services.bookings.book(worker.id, path_id(request))
    shift = await c.services.shifts.require(booking.shift_id)
    c.notify(c.notifier.shift_booked(shift, worker))
    return created(await _view(c, booking, worker.id))


@routes.get("/api/v1/me/bookings")
async def my_bookings(request: web.Request) -> web.Response:
    c = ctx(request)
    worker = await current_worker(request)
    scope = request.query.get("scope", "active")
    if scope not in SCOPES:
        raise ApiError(400, "invalid_query", "Параметр scope: active или all.")
    limit = query_int(request, "limit", default=20, min_value=1, max_value=50)
    views = await c.services.bookings.list_for_worker(worker.id, active_only=scope == "active", limit=limit)
    return ok([await _view(c, v.booking, worker.id) for v in views])


@routes.post("/api/v1/bookings/{id}/cancel")
async def cancel(request: web.Request) -> web.Response:
    c = ctx(request)
    worker = await current_worker(request)
    result = await c.services.bookings.cancel_by_worker(worker.id, path_id(request))
    c.notify(c.notifier.booking_cancelled(result))
    return ok({
        "booking": await _view(c, result.booking, worker.id),
        "late": result.late,
        "strikes": result.worker.strikes,
        "max_strikes": c.services.settings.max_strikes,
        "blocked": result.worker.blocked,
    })


@routes.post("/api/v1/bookings/{id}/check-in")
async def check_in(request: web.Request) -> web.Response:
    """Отметка прихода: геопозиция в радиусе объекта или 4-значный код от работодателя."""
    c = ctx(request)
    worker = await current_worker(request)
    booking_id = path_id(request)
    fields = Fields(await read_json(request))
    attendance = c.services.attendance
    if fields.has("code"):
        code = fields.string("code", max_len=4)
        if code and not CODE.match(code):
            fields.fail("code", "Код — 4 цифры.")
        fields.check()
        result = await attendance.check_in_by_code(worker.id, booking_id, code)
    else:
        lat = fields.number("lat", min_value=-90, max_value=90)
        lon = fields.number("lon", min_value=-180, max_value=180)
        fields.check()
        result = await attendance.check_in_by_location(worker.id, booking_id, lat, lon)
    c.notify(c.notifier.checked_in(result))
    return ok(await _view(c, result.booking, worker.id))


@routes.post("/api/v1/bookings/{id}/check-out")
async def check_out(request: web.Request) -> web.Response:
    c = ctx(request)
    worker = await current_worker(request)
    result = await c.services.attendance.check_out(worker.id, path_id(request))
    c.notify(c.notifier.checked_out(result))
    return ok(await _view(c, result.booking, worker.id))


@routes.post("/api/v1/bookings/{id}/confirm")
async def confirm(request: web.Request) -> web.Response:
    c = ctx(request)
    employer = await current_employer(request)
    result = await c.services.attendance.confirm(employer.id, path_id(request))
    c.notify(c.notifier.booking_confirmed(result))
    if c.services.escrow.enabled:
        c.notify(run_payouts(c, result.booking.id))  # безопасная сделка: выплата исполнителю сразу
    return ok(await _employer_view(c, result.booking, employer.id))


@routes.post("/api/v1/bookings/{id}/no-show")
async def no_show(request: web.Request) -> web.Response:
    c = ctx(request)
    employer = await current_employer(request)
    result = await c.services.attendance.mark_no_show(employer.id, path_id(request))
    c.notify(c.notifier.no_show(result))
    return ok(await _employer_view(c, result.booking, employer.id))


@routes.post("/api/v1/bookings/{id}/ratings")
async def rate(request: web.Request) -> web.Response:
    c = ctx(request)
    user = await current_user(request)
    fields = Fields(await read_json(request))
    score = fields.integer("score", min_value=1, max_value=5)
    fields.check()
    result = await c.services.ratings.rate(user.id, path_id(request), score)
    return created({"booking_id": result.booking_id, "score": result.score})


@routes.get("/api/v1/me/earnings")
async def earnings(request: web.Request) -> web.Response:
    c = ctx(request)
    worker = await current_worker(request)
    summary = await c.services.payouts.earnings(worker.id, recent=RECENT_PAYOUTS)
    guaranteed = await c.services.escrow.guaranteed_for_worker(worker.id)
    return ok(earnings_json(summary, worker, c.tz, guaranteed=guaranteed))
