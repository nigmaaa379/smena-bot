"""Преобразование доменных объектов в JSON. Наружу — только то, что нужно экрану."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from ..categories import plain_title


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


def shift_json(shift, tz: ZoneInfo, *, employer=None, owner: bool = False) -> dict:
    data = {
        "id": shift.id,
        "title": shift.title,
        "category": shift.category,
        "category_title": plain_title(shift.category),
        "region": shift.region,
        "city": shift.city,
        "address": shift.address,
        "lat": shift.lat,
        "lon": shift.lon,
        "starts_at": iso(shift.starts_at, tz),
        "ends_at": iso(shift.ends_at, tz),
        "hours": shift.hours,
        "pay": shift.pay,
        "slots": shift.slots,
        "booked": shift.booked,
        "free_slots": shift.free_slots,
        "description": shift.description,
        "status": shift.status,
    }
    if employer is not None:
        data["employer"] = {"name": employer.display_name, "rating": employer.rating,
                            "rating_count": employer.rating_count}
    if owner:
        data["checkin_code"] = shift.checkin_code  # код видит только работодатель — показывает на объекте
    return data


def booking_json(booking, shift, tz: ZoneInfo, settings, *, employer=None, contact: bool = False,
                 rated: bool | None = None, embed_shift: bool = True) -> dict:
    data = {
        "id": booking.id,
        "shift_id": booking.shift_id,
        "status": booking.status,
        "created_at": iso(booking.created_at, tz),
        "cancelled_at": iso(booking.cancelled_at, tz),
        "checkin_at": iso(booking.checkin_at, tz),
        "checkout_at": iso(booking.checkout_at, tz),
        "checkin_opens_at": iso(shift.starts_at - timedelta(minutes=settings.checkin_before_min), tz),
        "checkin_closes_at": iso(shift.starts_at + timedelta(minutes=settings.checkin_after_min), tz),
        "free_cancel_until": iso(shift.starts_at - timedelta(hours=settings.free_cancel_hours), tz),
        "rate_until": iso(shift.ends_at + timedelta(days=settings.rating_window_days), tz),
    }
    if rated is not None:
        data["rated"] = rated
    if embed_shift:
        data["shift"] = shift_json(shift, tz, employer=employer)
    if contact and employer is not None and booking.status in ("booked", "checked_in", "checked_out"):
        data["employer_phone"] = employer.phone  # телефон работодателя — только записанному исполнителю
    return data


def roster_json(entry, tz: ZoneInfo, *, rated: bool) -> dict:
    booking, worker = entry.booking, entry.worker
    return {
        "id": booking.id,
        "status": booking.status,
        "created_at": iso(booking.created_at, tz),
        "checkin_at": iso(booking.checkin_at, tz),
        "checkout_at": iso(booking.checkout_at, tz),
        "rated": rated,
        "worker": {"name": worker.full_name, "phone": worker.phone, "rating": worker.rating,
                   "rating_count": worker.rating_count, "strikes": worker.strikes},
    }


def payout_json(view, tz: ZoneInfo) -> dict:
    payout, shift = view.payout, view.shift
    return {
        "id": payout.id,
        "amount": payout.amount,
        "status": payout.status,
        "created_at": iso(payout.created_at, tz),
        "paid_at": iso(payout.paid_at, tz),
        "shift": {"id": shift.id, "title": shift.title, "starts_at": iso(shift.starts_at, tz)},
    }


def earnings_json(earnings, user, tz: ZoneInfo) -> dict:
    return {
        "pending": earnings.pending,
        "paid": earnings.paid,
        "month": earnings.month,
        "completed": earnings.completed,
        "payout_bank": user.payout_bank,
        "payout_phone": user.phone,
        "recent": [payout_json(v, tz) for v in earnings.recent],
    }


def admin_user_json(user) -> dict:
    """Карточка для администратора: полные реквизиты нужны для проверки компании и выплат."""
    return {
        "id": user.id,
        "role": user.role,
        "full_name": user.full_name,
        "company_name": user.company_name,
        "phone": user.phone,
        "region": user.region,
        "city": user.city,
        "inn": user.inn,
        "verified": user.verified,
        "blocked": user.blocked,
        "strikes": user.strikes,
        "rating": user.rating,
        "rating_count": user.rating_count,
    }


def admin_payout_json(view, tz: ZoneInfo) -> dict:
    data = payout_json(view, tz)
    worker = view.worker
    data["worker"] = {"id": worker.id, "name": worker.full_name, "phone": worker.phone,
                      "bank": worker.payout_bank, "inn": worker.inn}
    return data


def stats_json(stats) -> dict:
    return {
        "workers": stats.workers,
        "employers": stats.employers,
        "employers_pending": stats.employers_pending,
        "blocked": stats.blocked,
        "open_shifts": stats.open_shifts,
        "bookings_30d": stats.bookings_30d,
        "fill_rate": stats.fill_rate,
        "payouts_pending": stats.payouts_pending,
        "payouts_paid_30d": stats.payouts_paid_30d,
        "workers_by_region": stats.workers_by_region,
    }
