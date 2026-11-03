"""Справочники и правила сервиса — приложение строит по ним фильтры и подсказки."""
from __future__ import annotations

from aiohttp import web

from ...categories import CATEGORIES, plain_title
from ...regions import CITY_COORDS, MAX_DISTANCE_FROM_CITY_KM, REGIONS
from ...services import bookings, pricing, shifts
from ...services.crashes import STACK_MAX
from ...services.companies import BASES_BY_FORM, LEGAL_FORMS, SIGNATORY_BASES
from ...services.legal import OFFER_VERSION, offer_url
from ...services.npd import MY_TAX_URL
from ...services.otp import CODE_LENGTH
from ...services.support import MESSAGE_MAX as SUPPORT_MESSAGE_MAX, MESSAGE_MIN as SUPPORT_MESSAGE_MIN
from ...services.support import TOPICS as SUPPORT_TOPICS
from ...services.tax import FORM_TITLES, HOW_TO_REGISTER
from ...services.escrow import EMPLOYER_REASONS, MAX_COMMENT, MIN_COMMENT, WORKER_REASONS
from ..context import ctx
from ..responses import ok

routes = web.RouteTableDef()

CONSENT_TEXT = (
    "Для работы сервиса мы обрабатываем ваши ФИО, дату рождения, телефон, ИНН, город "
    "(ИНН — в том числе для проверки статуса самозанятого или ИП в ФНС) "
    "и геопозицию во время отметки на смене (152-ФЗ «О персональных данных»). "
    "Данные используются только для подбора смен, расчётов и связи с вами и не передаются "
    "третьим лицам, кроме работодателя смены, на которую вы записались, и платёжного партнёра (банка), "
    "который проводит оплату и выплаты. "
    "Отозвать согласие можно в профиле: «Удалить аккаунт»."
)


def meta_payload(settings, tz_name: str, bot_username: str, *, lookup_enabled: bool = False,
                 push: dict[str, bool] | None = None) -> dict:
    return {
        "regions": [
            {"name": region, "cities": [
                {"name": city, "lat": CITY_COORDS[city][0], "lon": CITY_COORDS[city][1]} for city in cities
            ]}
            for region, cities in REGIONS.items()
        ],
        "categories": [{"code": code, "title": plain_title(code)} for code in CATEGORIES],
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
        "escrow": {
            "enabled": settings.escrow_enabled,
            "required": settings.funding_required,
            "fee_pct": settings.escrow_fee_pct,
            "auto_release_h": settings.auto_confirm_after_h,
            "dispute_window_h": settings.dispute_window_h,
            "comment_min": MIN_COMMENT,
            "comment_max": MAX_COMMENT,
        },
        # Тарифы и опции (services/pricing.py): mode = tariffs | flat (одна комиссия escrow.fee_pct).
        "pricing": {"mode": settings.pricing, **pricing.catalog(settings.vat_pct),
                    "payout_delay_h": settings.payout_delay_h if settings.tariffs_enabled else 0,
                    "early_access_min": settings.early_access_min if settings.tariffs_enabled else 0,
                    "contacts_before_h": 2},
        "wallet": {
            "cards": settings.escrow_enabled,
            "topups": settings.escrow_enabled and settings.invoice_recipient is not None,
            "topup_min": settings.topup_min,
            "sbp": True,
        },
        "dispute_reasons": {
            "worker": [{"code": k, "title": v} for k, v in WORKER_REASONS.items()],
            "employer": [{"code": k, "title": v} for k, v in EMPLOYER_REASONS.items()],
        },
        "documents": {
            "offer_version": OFFER_VERSION,
            "offer_url": offer_url(settings),
            "offer_required": bool(settings.offer_required),
        },
        "auth": {
            "methods": (["telegram"] if bot_username else []) + settings.auth_methods,
            "otp_length": CODE_LENGTH,
            "otp_resend_s": settings.otp_resend_s,
        },
        "tax": {
            # Исполнители — только самозанятые или ИП: статус проверяется в ФНС автоматически
            "forms": [{"code": k, "title": v} for k, v in FORM_TITLES.items()],
            "my_tax_url": MY_TAX_URL,
            "how_to_register": HOW_TO_REGISTER,
        },
        "company": {
            "lookup_enabled": lookup_enabled,  # автозаполнение по ИНН и БИК
            "legal_forms": [{"code": k, "title": v} for k, v in LEGAL_FORMS.items()],
            "signatory_bases": [
                {"code": k, "title": v, "forms": [f for f, bases in BASES_BY_FORM.items() if k in bases]}
                for k, v in SIGNATORY_BASES.items()
            ],
        },
        "consent_text": CONSENT_TEXT,
        "support": {
            "topics": [{"code": k, "title": v} for k, v in SUPPORT_TOPICS.items()],
            "message_min": SUPPORT_MESSAGE_MIN,
            "message_max": SUPPORT_MESSAGE_MAX,
            "contact": settings.support_contact,
        },
        # Куда сервер умеет слать пуши (настроены ключи APNs / FCM / RuStore Push).
        "push": push or {"ios": False, "android": False, "rustore": False},
        # Свои отчёты о падениях: приложение отправляет их при следующем запуске (POST /api/v1/crashes).
        "crashes": {"enabled": True, "stack_max": STACK_MAX},
        "legal": {
            "privacy_url": settings.privacy_url,
            "terms_url": settings.terms_url,
            "support": settings.support_contact,
        },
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
    return ok(meta_payload(c.services.settings, c.services.settings.timezone, c.bot_username,
                           lookup_enabled=c.services.companies.lookup_enabled, push=c.services.push.platforms))
