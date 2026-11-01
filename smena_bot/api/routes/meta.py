"""Справочники и правила сервиса — приложение строит по ним фильтры и подсказки."""
from __future__ import annotations

from aiohttp import web

from ...categories import CATEGORIES
from ...regions import CITY_COORDS, MAX_DISTANCE_FROM_CITY_KM, REGIONS
from ...services import bookings, shifts
from ..context import ctx
from ..responses import ok

routes = web.RouteTableDef()

CONSENT_TEXT = (
    "Для работы сервиса мы обрабатываем ваши ФИО, дату рождения, телефон, ИНН, город "
    "и геопозицию во время отметки на смене (152-ФЗ «О персональных данных»). "
    "Данные используются только для подбора смен, расчётов и связи с вами и не передаются "
    "третьим лицам, кроме работодателя смены, на которую вы записались. "
    "Отозвать согласие можно в профиле: «Удалить аккаунт»."
)


def plain_title(title: str) -> str:
    """Названия категорий в боте начинаются с эмодзи; в приложении — свои иконки."""
    head, _, rest = title.partition(" ")
    return rest if rest and not head.isalnum() else title


def meta_payload(settings, tz_name: str, bot_username: str) -> dict:
    return {
        "regions": [
            {"name": region, "cities": [
                {"name": city, "lat": CITY_COORDS[city][0], "lon": CITY_COORDS[city][1]} for city in cities
            ]}
            for region, cities in REGIONS.items()
        ],
        "categories": [{"code": code, "title": plain_title(title)} for code, title in CATEGORIES.items()],
        "rules": {
            "free_cancel_hours": settings.free_cancel_hours,
            "max_strikes": settings.max_strikes,
            "checkin_before_min": settings.checkin_before_min,
            "checkin_after_min": settings.checkin_after_min,
            "checkin_radius_m": settings.checkin_radius_m,
            "rating_window_days": settings.rating_window_days,
            "auto_confirm_after_h": settings.auto_confirm_after_h,
            "min_book_before_min": int(bookings.MIN_BOOK_BEFORE.total_seconds() // 60),
            "min_lead_min": int(shifts.MIN_LEAD.total_seconds() // 60),
            "max_ahead_days": shifts.MAX_AHEAD.days,
            "min_duration_h": int(shifts.MIN_DURATION.total_seconds() // 3600),
            "max_duration_h": int(shifts.MAX_DURATION.total_seconds() // 3600),
            "min_pay": shifts.MIN_PAY,
            "max_pay": shifts.MAX_PAY,
            "max_slots": shifts.MAX_SLOTS,
            "max_distance_from_city_km": MAX_DISTANCE_FROM_CITY_KM,
        },
        "consent_text": CONSENT_TEXT,
        "timezone": tz_name,
        "bot_username": bot_username,
    }


@routes.get("/api/v1/health")
async def health(request: web.Request) -> web.Response:
    await ctx(request).services.db.fetchone("SELECT 1")
    return ok({"status": "ok"})


@routes.get("/api/v1/meta")
async def meta(request: web.Request) -> web.Response:
    c = ctx(request)
    return ok(meta_payload(c.services.settings, c.services.settings.timezone, c.bot_username))
