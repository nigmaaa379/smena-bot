"""Преобразование доменных объектов в JSON. Наружу — только то, что нужно экрану."""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo


def iso(value: datetime | None, tz: ZoneInfo) -> str | None:
    """В базе — наивное время МСК; в API — ISO 8601 с явным смещением."""
    return value.replace(tzinfo=tz).isoformat() if value else None


def iso_date(value: str | date | None) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) else value.isoformat()


def mask_inn(inn: str) -> str:
    """ИНН целиком на экране не нужен — показываем последние 4 цифры."""
    return "•" * max(len(inn) - 4, 0) + inn[-4:] if inn else ""


def profile_json(user, settings) -> dict:
    return {
        "role": user.role,
        "full_name": user.full_name,
        "company_name": user.company_name,
        "display_name": user.display_name,
        "phone": user.phone,
        "region": user.region,
        "city": user.city,
        "inn_masked": mask_inn(user.inn),
        "birth_date": iso_date(user.birth_date),
        "verified": user.verified,
        "blocked": user.blocked,
        "strikes": user.strikes,
        "max_strikes": settings.max_strikes,
        "notify_new": user.notify_new,
        "rating": user.rating,
        "rating_count": user.rating_count,
        "payout_bank": user.payout_bank,
    }


def me_json(telegram_id: int, user, settings) -> dict:
    return {
        "telegram_id": telegram_id,
        "is_admin": telegram_id in settings.admin_ids,
        "registered": user is not None,
        "profile": profile_json(user, settings) if user else None,
    }
