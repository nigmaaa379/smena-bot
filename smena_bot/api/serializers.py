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


def tax_json(user, tz=None) -> dict:
    """Налоговый статус исполнителя: можно ли брать смены и что делать, если нельзя."""
    from ..services.npd import MY_TAX_URL
    from ..services.tax import FORM_TITLES, status_message

    return {
        "status": user.tax_status,
        "form": user.tax_form,
        "form_title": FORM_TITLES.get(user.tax_form) if user.tax_form else None,
        "ogrnip": user.tax_ogrnip,
        "checked_at": iso(user.tax_checked_at, tz) if tz else None,
        "can_book": user.can_book,
        "message": status_message(user),
        "my_tax_url": MY_TAX_URL,
    }


def company_json(company, tz=None) -> dict:
    from ..services.companies import LEGAL_FORMS, SIGNATORY_BASES

    return {
        "legal_form": company.legal_form,
        "legal_form_title": LEGAL_FORMS.get(company.legal_form, company.legal_form),
        "inn": company.inn,
        "kpp": company.kpp,
        "ogrn": company.ogrn,
        "full_name": company.full_name,
        "short_name": company.short_name,
        "legal_address": company.legal_address,
        "source": company.source,
        "registry_status": company.registry_status,
        "signatory_name": company.signatory_name,
        "signatory_position": company.signatory_position,
        "signatory_basis": company.signatory_basis,
        "signatory_basis_title": SIGNATORY_BASES.get(company.signatory_basis, company.signatory_basis),
        "signatory_doc": company.signatory_doc,
        "bik": company.bik,
        "bank_name": company.bank_name,
        "account": company.account,
        "corr_account": company.corr_account,
        "doc_email": company.doc_email,
        "checked_at": iso(company.checked_at, tz) if tz else None,
        "updated_at": iso(company.updated_at, tz) if tz else None,
    }


def company_info_json(info) -> dict:
    """Сведения ЕГРЮЛ/ЕГРИП для автозаполнения формы."""
    return {
        "legal_form": info.legal_form,
        "inn": info.inn,
        "kpp": info.kpp,
        "ogrn": info.ogrn,
        "full_name": info.full_name,
        "short_name": info.short_name,
        "legal_address": info.legal_address,
        "status": info.status,
        "status_title": info.status_title,
        "active": info.active,
        "manager_name": info.manager_name,
        "manager_post": info.manager_post,
    }


def bank_json(bank) -> dict:
    return {"bik": bank.bik, "name": bank.name, "corr_account": bank.corr_account}


def profile_json(user, settings, *, company=None, tz=None) -> dict:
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
        "tax": tax_json(user, tz) if user.is_worker else None,
        "company": company_json(company, tz) if company is not None else None,
    }


def identity_json(identity, tz) -> dict:
    from ..services.accounts import PROVIDER_TITLES, is_telegram_born

    return {
        "id": identity.id,
        "provider": identity.provider,
        "title": PROVIDER_TITLES.get(identity.provider, identity.provider),
        "display": identity.display or _identity_display(identity),
        "created_at": iso(identity.created_at, tz),
        "removable": not (identity.provider == "telegram" and identity.subject == str(identity.user_id)
                          and is_telegram_born(identity.user_id)),
    }


def _identity_display(identity) -> str:
    from ..services.senders import mask

    if identity.provider in ("email", "phone"):
        return mask(identity.subject) if identity.provider == "phone" else identity.subject
    return ""


def me_json(user_id: int, user, settings, *, identities=(), telegram_id: int | None = None,
            prefill: dict | None = None, tz=None, company=None) -> dict:
    return {
        "user_id": user_id,
        "telegram_id": telegram_id,
        "is_admin": user_id in settings.admin_ids,
        "registered": user is not None,
        "profile": profile_json(user, settings, company=company, tz=tz) if user else None,
        "identities": [identity_json(i, tz) for i in identities],
        "prefill": None if user else (prefill or {}),
    }


def shift_json(shift, tz: ZoneInfo, *, employer=None, owner: bool = False, funding: dict | None = None) -> dict:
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
        "funded": shift.funded,  # «Оплата гарантирована»: деньги внесены до начала смены
        "audience": shift.audience,   # all | team — только своей команде компании
        "guarantee": shift.guarantee,  # гарантия выхода: замена при поздней отмене или невыходе
        "urgent": shift.urgent,       # «Срочно» — наверху ленты
        "insurance": shift.insurance,  # страховка от несчастного случая
    }
    if funding is not None:
        data["funding"] = funding
    if employer is not None:
        data["employer"] = {"name": employer.display_name, "rating": employer.rating,
                            "rating_count": employer.rating_count}
    if owner:
        data["checkin_code"] = shift.checkin_code  # код видит только работодатель — показывает на объекте
    return data


def booking_json(booking, shift, tz: ZoneInfo, settings, *, employer=None, contact: bool = False,
                 rated: bool | None = None, embed_shift: bool = True, escrow: dict | None = None,
                 dispute: dict | None = None, can_dispute: bool = False) -> dict:
    data = {
        "id": booking.id,
        "shift_id": booking.shift_id,
        "status": booking.status,
        "created_at": iso(booking.created_at, tz),
        "cancelled_at": iso(booking.cancelled_at, tz),
        "checkin_at": iso(booking.checkin_at, tz),
        "checkout_at": iso(booking.checkout_at, tz),
        "checkin_opens_at": iso(shift.starts_at - timedelta(minutes=settings.checkin_before_min), tz),
        "checkin_closes_at": iso(max(shift.starts_at, booking.created_at)
                                 + timedelta(minutes=settings.checkin_after_min), tz),
        "free_cancel_until": iso(shift.starts_at - timedelta(hours=settings.free_cancel_hours), tz),
        "rate_until": iso(shift.ends_at + timedelta(days=settings.rating_window_days), tz),
        "escrow": escrow,
        "dispute": dispute,
        "can_dispute": can_dispute,
    }
    if rated is not None:
        data["rated"] = rated
    if embed_shift:
        data["shift"] = shift_json(shift, tz, employer=employer)
    if employer is not None and booking.status in ("booked", "checked_in", "checked_out"):
        # Телефон работодателя — только записанному исполнителю и только когда контакты открыты (TeamService).
        if contact:
            data["employer_phone"] = employer.phone
        data["contacts_open_at"] = None if contact else iso(shift.starts_at - timedelta(hours=2), tz)
    return data


def roster_json(entry, tz: ZoneInfo, *, rated: bool, escrow: dict | None = None,
                dispute: dict | None = None, can_dispute: bool = False, contact: bool = True,
                level: str | None = None) -> dict:
    booking, worker = entry.booking, entry.worker
    return {
        "escrow": escrow,
        "dispute": dispute,
        "can_dispute": can_dispute,
        "id": booking.id,
        "status": booking.status,
        "created_at": iso(booking.created_at, tz),
        "checkin_at": iso(booking.checkin_at, tz),
        "checkout_at": iso(booking.checkout_at, tz),
        "rated": rated,
        # Телефон — после первой совместной смены, своей команде сразу, иначе за 2 ч до начала.
        # Скрытый — пустая строка (старые версии приложений ждут строку) и phone_hidden = true.
        "worker": {"id": worker.id, "name": worker.full_name, "phone": worker.phone if contact else "",
                   "phone_hidden": not contact, "rating": worker.rating, "rating_count": worker.rating_count,
                   "strikes": worker.strikes, "level": level},
    }


def payout_json(view, tz: ZoneInfo) -> dict:
    payout, shift = view.payout, view.shift
    return {
        "id": payout.id,
        "amount": payout.amount,
        "net": payout.net,                    # придёт исполнителю (за вычетом удержания за мгновенную выплату)
        "instant": payout.instant,
        "instant_fee": payout.instant_fee,
        "available_at": iso(payout.available_at, tz),   # обычная выплата уйдёт не раньше
        # «Получить сейчас» — для обычной выплаты, которая ещё не отправлена
        "can_instant": (payout.status == "pending" and not payout.instant and payout.available_at is not None
                        and not payout.provider_payout_id),
        "status": payout.status,
        "created_at": iso(payout.created_at, tz),
        "paid_at": iso(payout.paid_at, tz),
        "error": payout.payout_error if payout.status == "pending" else None,
        "shift": {"id": shift.id, "title": shift.title, "starts_at": iso(shift.starts_at, tz)},
    }


def earnings_json(earnings, user, tz: ZoneInfo, *, guaranteed: int = 0) -> dict:
    return {
        "guaranteed": guaranteed,
        "pending": earnings.pending,
        "paid": earnings.paid,
        "month": earnings.month,
        "completed": earnings.completed,
        "payout_bank": user.payout_bank,
        "payout_phone": user.phone,
        "recent": [payout_json(v, tz) for v in earnings.recent],
    }


def admin_user_json(user, company=None, tz=None) -> dict:
    """Карточка для администратора: полные реквизиты нужны для проверки компании и выплат."""
    return {
        "tax": tax_json(user, tz) if user.is_worker else None,
        "company": company_json(company, tz) if company is not None else None,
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


# --- безопасная сделка -----------------------------------------------------------------------

def breakdown_json(b) -> dict:
    """Расшифровка цены смены (services/pricing.Breakdown): все суммы в ₽, fee — с НДС."""
    return {
        "amount": b.amount,
        "commission": b.commission,
        "commission_pct": b.commission_pct,
        "guarantee": b.guarantee,
        "urgent": b.urgent,
        "insurance": b.insurance,
        "vat": b.vat,
        "fee": b.fee,
        "total": b.total,
        "team_only": b.team_only,
    }


def funding_json(funding, tz: ZoneInfo) -> dict:
    deposit, quote = funding.deposit, funding.quote
    return {
        "breakdown": breakdown_json(quote),
        "charged": breakdown_json(funding.charged) if funding.charged else None,  # итог после расчёта
        "fee_charged": deposit.fee_charged if deposit and deposit.status == "settled" else None,
        "required": funding.required,
        "status": funding.status,  # unfunded | pending | funded | settled
        "amount": quote.amount,
        "fee": quote.fee,
        "total": quote.total,
        "confirmation_url": deposit.confirmation_url if deposit and deposit.status == "pending" else None,
        "paid_at": iso(deposit.paid_at, tz) if deposit else None,
        "refunded_amount": deposit.refunded_amount if deposit and deposit.status == "settled" else None,
        "source": deposit.source if deposit and deposit.status != "cancelled" else None,
    }


def escrow_json(state, tz: ZoneInfo) -> dict:
    return {
        "status": state.status,  # held | disputed | released | paid | refunded | returned
        "amount": state.amount,
        "release_at": iso(state.release_at, tz),
        "payout_status": state.payout_status,
        "payout_error": state.payout_error,
    }


def dispute_json(dispute, tz: ZoneInfo) -> dict:
    from ..services.escrow import EMPLOYER_REASONS, WORKER_REASONS

    reasons = WORKER_REASONS if dispute.opened_role == "worker" else EMPLOYER_REASONS
    return {
        "id": dispute.id,
        "booking_id": dispute.booking_id,
        "opened_by": dispute.opened_role,
        "reason": dispute.reason,
        "reason_title": reasons.get(dispute.reason, dispute.reason),
        "comment": dispute.comment,
        "status": dispute.status,
        "resolution": dispute.resolution,
        "worker_amount": dispute.worker_amount,
        "resolution_comment": dispute.resolution_comment,
        "created_at": iso(dispute.created_at, tz),
        "resolved_at": iso(dispute.resolved_at, tz),
    }


def _party(user) -> dict | None:
    if user is None:
        return None
    return {"id": user.id, "name": user.display_name, "phone": user.phone}


def admin_dispute_json(view, tz: ZoneInfo) -> dict:
    data = dispute_json(view.dispute, tz)
    booking, shift = view.booking, view.shift
    data["booking"] = {"id": booking.id, "status": booking.status, "checkin_at": iso(booking.checkin_at, tz),
                       "checkout_at": iso(booking.checkout_at, tz)}
    data["shift"] = {"id": shift.id, "title": shift.title, "city": shift.city, "address": shift.address,
                     "starts_at": iso(shift.starts_at, tz), "ends_at": iso(shift.ends_at, tz), "pay": shift.pay,
                     "funded": shift.funded}
    data["worker"] = _party(view.worker)
    data["employer"] = _party(view.employer)
    return data


# --- кошелёк ---------------------------------------------------------------------------------

TRANSACTION_STATUS_TITLES = {
    "pending": "В обработке", "held": "В резерве", "done": "Готово", "failed": "Не прошла", "cancelled": "Отменено",
}
PAYOUT_STATUS_TITLES = {"done": "Выплачено", "pending": "Ждёт выплаты"}


def method_json(method, tz: ZoneInfo) -> dict:
    """Способ оплаты или выплаты. Токен провайдера и полный номер телефона наружу не отдаются."""
    from ..services.wallet import mask_phone

    return {
        "id": method.id,
        "purpose": method.purpose,            # payment | payout
        "type": method.type,                  # card | sbp
        "status": method.status,              # pending | active
        "title": method.title,
        "card_last4": method.card_last4,
        "card_type": method.card_type,
        "bank": method.bank,
        "phone_masked": mask_phone(method.phone) if method.phone else None,
        "is_default": method.is_default,
        "confirmation_url": method.confirmation_url if method.status == "pending" else None,
        "created_at": iso(method.created_at, tz),
    }


def transaction_json(tx, tz: ZoneInfo) -> dict:
    titles = PAYOUT_STATUS_TITLES if tx.kind == "payout" else {}
    return {
        "id": tx.key,
        "kind": tx.kind,                      # payout | shift_payment | refund | topup
        "title": tx.title,
        "amount": tx.amount,
        "status": tx.status,                  # pending | held | done | failed | cancelled
        "status_title": titles.get(tx.status) or TRANSACTION_STATUS_TITLES.get(tx.status, tx.status),
        "at": iso(tx.at, tz),
        "shift_id": tx.shift_id,
        "method_title": tx.method_title,
        "error": tx.error,
    }


def topup_json(topup, tz: ZoneInfo, *, recipient: dict | None, purpose: str, payer=None) -> dict:
    data = {
        "id": topup.id,
        "number": topup.number,
        "amount": topup.amount,
        "status": topup.status,               # awaiting | paid | cancelled
        "created_at": iso(topup.created_at, tz),
        "paid_at": iso(topup.paid_at, tz),
        "invoice": {
            "recipient": recipient,
            "purpose": purpose,
            "payer": ({"name": payer.full_name, "inn": payer.inn, "kpp": payer.kpp} if payer is not None else None),
        },
    }
    return data


# --- тарифы, своя команда, уровни ------------------------------------------------------------

def tariff_json(t, vat_pct: float) -> dict:
    from ..services.pricing import with_vat

    return {
        "code": t.code, "title": t.title, "monthly": t.monthly, "monthly_with_vat": with_vat(t.monthly, vat_pct),
        "per_point": t.per_point, "max_points": t.max_points, "new_pct": t.new_pct, "team_pct": t.team_pct,
        "guarantee_pct": t.guarantee_pct, "guarantee_included": t.guarantee_included, "hire_fee": t.hire_fee,
        "audience": t.audience,
    }


def subscription_json(sub, tz: ZoneInfo) -> dict:
    return {
        "tariff": sub.tariff.code,
        "title": sub.tariff.title,
        "points": sub.points,
        "until": iso(sub.until, tz),
        "next": sub.next.code if sub.next else None,
        "next_title": sub.next.title if sub.next else None,
        "price": sub.price,
        "price_with_vat": sub.price_with_vat,
        "new_pct": sub.tariff.new_pct,
        "team_pct": sub.tariff.team_pct,
        "guarantee_pct": sub.tariff.guarantee_pct,
        "guarantee_included": sub.tariff.guarantee_included,
        "hire_fee": sub.tariff.hire_fee,
    }


def level_json(level) -> dict:
    return {
        "code": level.code,                 # new | regular | reliable
        "title": level.title,
        "completed": level.completed,
        "rating": level.rating,
        "rating_count": level.rating_count,
        "clean": level.clean,
        "instant_free": level.instant_free,
        "early_access": level.early_access,
        "perks": level.perks,
        "hint": level.hint,
    }


def transfer_json(transfer, tz: ZoneInfo, *, employer=None, worker=None) -> dict:
    return {
        "id": transfer.id,
        "status": transfer.status,          # pending | accepted | declined | cancelled | expired
        "fee": transfer.fee,
        "hours": transfer.hours,
        "message": transfer.message,
        "created_at": iso(transfer.created_at, tz),
        "decided_at": iso(transfer.decided_at, tz),
        "employer": {"id": employer.id, "name": employer.display_name} if employer is not None else None,
        "worker": {"id": worker.id, "name": worker.full_name} if worker is not None else None,
    }


def member_json(view, tz: ZoneInfo, *, level: str | None = None) -> dict:
    from ..services.pricing import FREE_HIRE_HOURS

    m, w, stats = view.member, view.worker, view.stats
    return {
        "worker": {"id": w.id, "name": w.full_name, "phone": w.phone, "rating": w.rating,
                   "rating_count": w.rating_count, "level": level},
        "source": m.source,                 # invite | platform | auto
        "status": m.status,                 # active | hired
        "since": iso(m.created_at, tz),
        "completed": stats.completed,
        "hours": stats.hours,
        "team_rate": view.team_rate,
        "new_pair_left": 0 if view.team_rate else stats.new_pair_left,
        "hire_fee": view.hire_fee,
        "free_hire_hours_left": max(round(FREE_HIRE_HOURS - stats.hours, 1), 0),
        "offer": transfer_json(view.offer, tz) if view.offer else None,
    }


def worker_team_json(view, tz: ZoneInfo) -> dict:
    e = view.employer
    return {
        "employer": {"id": e.id, "name": e.display_name, "rating": e.rating, "rating_count": e.rating_count},
        "source": view.member.source,
        "since": iso(view.member.created_at, tz),
        "completed": view.stats.completed,
        "hours": view.stats.hours,
    }
