"""Смены: поиск, карточка, публикация и отмена работодателем, состав смены."""
from __future__ import annotations

from aiohttp import web

from ...categories import CATEGORIES
from ...regions import is_supported_city
from ...services.pricing import AUDIENCES, Options, tariff
from ...services.pricing import quote as price_quote
from ...services.shifts import MAX_SLOTS, ShiftDraft
from ..context import ApiContext, ctx
from ..escrow_views import booking_extras, funding_for
from ..guards import current_employer, principal
from ..parsing import Fields, path_id, query_bool, query_int, read_json
from ..responses import ApiError, created, not_found, ok
from ..serializers import booking_json, breakdown_json, roster_json, shift_json

routes = web.RouteTableDef()

PAGE_DEFAULT, PAGE_MAX = 20, 50


class EmployerCache:
    """Один запрос профиля на работодателя в пределах ответа."""

    def __init__(self, c: ApiContext) -> None:
        self.c = c
        self._cache: dict[int, object] = {}

    async def get(self, employer_id: int):
        if employer_id not in self._cache:
            self._cache[employer_id] = await self.c.services.users.get(employer_id)
        return self._cache[employer_id]


@routes.get("/api/v1/shifts")
async def search(request: web.Request) -> web.Response:
    c = ctx(request)
    me = await c.services.users.get(principal(request).user_id)
    city = request.query.get("city") or (me.city if me else "")
    if not is_supported_city(city):
        raise ApiError(400, "invalid_query", "Укажите город из Крыма, ДНР или ЛНР.")
    category = request.query.get("category") or None
    if category is not None and category not in CATEGORIES:
        raise ApiError(400, "invalid_query", "Неизвестная категория.")
    limit = query_int(request, "limit", default=PAGE_DEFAULT, min_value=1, max_value=PAGE_MAX)
    offset = query_int(request, "offset", default=0, min_value=0, max_value=10_000)
    viewer = me.id if me and me.is_worker else None
    priority = bool(viewer) and await c.services.team.is_reliable(viewer)  # ранний доступ «Надёжным»
    found = await c.services.shifts.list_open(city, category=category, limit=limit + 1, offset=offset,
                                              viewer_id=viewer, priority=priority)
    employers = EmployerCache(c)
    items = [shift_json(s, c.tz, employer=await employers.get(s.employer_id)) for s in found[:limit]]
    return ok(items, meta={"city": city, "limit": limit, "offset": offset, "has_more": len(found) > limit})


@routes.get("/api/v1/shifts/{id}")
async def detail(request: web.Request) -> web.Response:
    c = ctx(request)
    user_id = principal(request).user_id
    shift = await c.services.shifts.require(path_id(request))
    owner = shift.employer_id == user_id
    if (shift.audience == "team" and not owner and not await c.services.team.is_member(shift.employer_id, user_id)
            and not await c.services.bookings.find_for_worker(user_id, shift.id)):
        raise not_found("Смена не найдена.")
    data = shift_json(shift, c.tz, employer=await c.services.users.get(shift.employer_id), owner=owner,
                      funding=await funding_for(c, shift) if owner else None)
    booking = await c.services.bookings.find_for_worker(user_id, shift.id)
    data["my_booking"] = (booking_json(booking, shift, c.tz, c.services.settings, embed_shift=False,
                                       **await booking_extras(c, booking, shift, "worker"))
                          if booking else None)
    return ok(data)


def _draft(fields: Fields, tz) -> ShiftDraft:
    title = fields.string("title", max_len=100)
    category = fields.string("category", max_len=20)
    if category and category not in CATEGORIES:
        fields.fail("category", "Неизвестная категория.")
    city = fields.string("city", max_len=40)
    if city and not is_supported_city(city):
        fields.fail("city", "Сервис работает только в Крыму, ДНР и ЛНР.")
    address = fields.string("address", max_len=200)
    lat = fields.number("lat", min_value=-90, max_value=90)
    lon = fields.number("lon", min_value=-180, max_value=180)
    starts_at = fields.datetime_local("starts_at", tz)
    ends_at = fields.datetime_local("ends_at", tz)
    pay = fields.integer("pay", min_value=1, max_value=1_000_000)
    slots = fields.integer("slots", min_value=1, max_value=MAX_SLOTS)
    description = fields.string("description", required=False, max_len=1000)
    options = _options(fields)
    fields.check()
    return ShiftDraft(title=title, category=category, city=city, address=address, lat=lat, lon=lon,
                      starts_at=starts_at, ends_at=ends_at, pay=pay, slots=slots, description=description,
                      **options)


def _options(fields: Fields) -> dict:
    """Платные опции и аудитория смены (необязательные поля)."""
    audience = fields.string("audience", required=False, max_len=10, default="all") or "all"
    if audience not in AUDIENCES:
        fields.fail("audience", "Кому показать смену: all — всем, team — только своей команде.")
    return {"guarantee": bool(fields.boolean("guarantee", required=False)),
            "urgent": bool(fields.boolean("urgent", required=False)),
            "insurance": bool(fields.boolean("insurance", required=False)),
            "audience": audience}


@routes.post("/api/v1/shifts/quote")
async def quote(request: web.Request) -> web.Response:
    """Предпросмотр цены смены по тарифу компании — до публикации."""
    c = ctx(request)
    employer = await current_employer(request)
    fields = Fields(await read_json(request))
    pay = fields.integer("pay", min_value=1, max_value=1_000_000)
    slots = fields.integer("slots", min_value=1, max_value=MAX_SLOTS)
    options = _options(fields)
    fields.check()
    t = tariff(employer.tariff)
    if c.services.settings.tariffs_enabled and t.guarantee_included:
        options["guarantee"] = True
    breakdown = price_quote(pay, slots, Options(**options), c.services.billing.rates(employer))
    return ok({"breakdown": breakdown_json(breakdown), "tariff": t.code if c.services.settings.tariffs_enabled
               else "flat", "guarantee_included": c.services.settings.tariffs_enabled and t.guarantee_included})


@routes.post("/api/v1/shifts")
async def publish(request: web.Request) -> web.Response:
    c = ctx(request)
    employer = await current_employer(request)
    await c.services.documents.require_offer(employer.id)
    shift = await c.services.shifts.create(employer.id, _draft(Fields(await read_json(request)), c.tz))
    if not c.services.settings.funding_required:
        c.notify(c.notifier.shift_published(shift))
    # При безопасной сделке рассылка уйдёт после оплаты: POST /api/v1/shifts/{id}/funding.
    return created(shift_json(shift, c.tz, employer=employer, owner=True, funding=await funding_for(c, shift)))


@routes.post("/api/v1/shifts/{id}/cancel")
async def cancel(request: web.Request) -> web.Response:
    c = ctx(request)
    employer = await current_employer(request)
    shift_id = path_id(request)
    worker_ids = await c.services.bookings.cancel_shift(employer.id, shift_id)
    shift = await c.services.shifts.require(shift_id)
    c.notify(c.notifier.shift_cancelled(shift, worker_ids))
    if c.services.escrow.enabled:
        c.notify(c.services.escrow.settle_finished())  # возврат оплаты отменённой смены
    return ok({"shift": shift_json(shift, c.tz, employer=employer, owner=True, funding=await funding_for(c, shift)),
               "notified": len(worker_ids)})


@routes.get("/api/v1/me/shifts")
async def my_shifts(request: web.Request) -> web.Response:
    c = ctx(request)
    employer = await current_employer(request)
    include_past = query_bool(request, "include_past")
    shifts = await c.services.shifts.list_for_employer(employer.id, include_past=include_past)
    return ok([shift_json(s, c.tz, employer=employer, owner=True, funding=await funding_for(c, s)) for s in shifts])


@routes.get("/api/v1/shifts/{id}/bookings")
async def roster(request: web.Request) -> web.Response:
    c = ctx(request)
    employer = await current_employer(request)
    shift = await c.services.shifts.require(path_id(request))
    if shift.employer_id != employer.id:
        raise not_found("Смена не найдена.")
    entries = await c.services.bookings.roster(shift.id)
    return ok([roster_json(e, c.tz, rated=await c.services.ratings.has_rated(employer.id, e.booking.id),
                           contact=await c.services.team.contacts_open(employer.id, e.worker.id, shift),
                           level=(await c.services.team.level(e.worker)).code,
                           **await booking_extras(c, e.booking, shift, "employer"))
               for e in entries])
