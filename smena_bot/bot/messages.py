"""Тексты уведомлений второй стороне. Общие для обработчиков бота и действий из приложения."""
from __future__ import annotations

from . import keyboards as kb
from .texts import fmt_money, h

EMPLOYER_APPROVED = "✅ Компания проверена! Теперь можно публиковать смены: «➕ Создать смену»."
EMPLOYER_REJECTED = "❌ Заявка компании отклонена. Свяжитесь с поддержкой для уточнения."


def shift_cancelled(shift) -> str:
    return (f"❌ Работодатель отменил смену «{h(shift.title)}» {shift.starts_at:%d.%m %H:%M}. "
            f"Штрафа нет — подберите другую смену: «{kb.BTN_FIND}».")


def shift_booked(shift, worker) -> str:
    return (f"👤 На смену «{h(shift.title)}» {shift.starts_at:%d.%m %H:%M} записался {h(worker.full_name)} "
            f"(мест осталось: {max(shift.free_slots, 0)}).")


def booking_cancelled(result) -> str:
    return (f"↩️ {h(result.worker.full_name)} отменил(а) запись на «{h(result.shift.title)}» "
            f"{result.shift.starts_at:%d.%m %H:%M}. Место снова доступно в поиске.")


def checked_in(result) -> str:
    return (f"🟢 {h(result.worker.full_name)} отметился на смене «{h(result.shift.title)}» "
            f"в {result.booking.checkin_at:%H:%M}.")


def checked_out(result) -> str:
    return f"🏁 {h(result.worker.full_name)} завершил смену «{h(result.shift.title)}». Подтвердите выполнение:"


def booking_confirmed(result) -> str:
    return (f"✅ Работодатель подтвердил смену «{h(result.shift.title)}».\n"
            f"💰 К выплате: {fmt_money(result.shift.pay)} — смотрите «{kb.BTN_EARNINGS}».\nОцените работодателя:")


def payout_paid(view) -> str:
    return (f"💸 Выплата {fmt_money(view.payout.amount)} за смену «{h(view.shift.title)}» "
            f"{view.shift.starts_at:%d.%m} отправлена по СБП. Проверьте поступление в банке.")


# --- безопасная сделка -----------------------------------------------------------------------

def funding_request(shift, quote) -> str:
    fee = f" + комиссия сервиса {fmt_money(quote.fee)}" if quote.fee else ""
    return (f"💳 Оплатите смену «{h(shift.title)}», чтобы её увидели исполнители.\n"
            f"К оплате: {fmt_money(quote.total)} (оплата {shift.slots} × {fmt_money(shift.pay)}{fee}).\n\n"
            "🛡 Безопасная сделка: деньги хранятся у платёжного партнёра НаСмену. Исполнитель получит оплату "
            "только после того, как вы подтвердите смену. Неиспользованное вернётся вам.")


def shift_funded(shift) -> str:
    return (f"✅ Оплата смены «{h(shift.title)}» {shift.starts_at:%d.%m %H:%M} получена. "
            "Смена опубликована — исполнители уже видят её с отметкой «Оплата гарантирована».")


def dispute_opened(view, *, for_admin: bool = False) -> str:
    from ..services.escrow import EMPLOYER_REASONS, WORKER_REASONS

    d, s = view.dispute, view.shift
    reasons = WORKER_REASONS if d.opened_role == "worker" else EMPLOYER_REASONS
    who = "Исполнитель" if d.opened_role == "worker" else "Работодатель"
    text = (f"⚖️ {who} открыл спор по смене «{h(s.title)}» {s.starts_at:%d.%m %H:%M}.\n"
            f"Причина: {h(reasons.get(d.reason, d.reason))}\n«{h(d.comment)}»\n\n")
    if for_admin:
        worker = view.worker.full_name if view.worker else "—"
        employer = view.employer.display_name if view.employer else "—"
        return text + (f"Исполнитель: {h(worker)}; работодатель: {h(employer)}; сумма: {fmt_money(s.pay)}.\n"
                       f"Спор №{d.id} — решите в приложении: «Админка → Споры».")
    return text + "💰 Оплата заморожена до решения поддержки НаСмену. Мы свяжемся с обеими сторонами."


def dispute_resolved(view) -> str:
    d, s = view.dispute, view.shift
    amount = d.worker_amount or 0
    if d.resolution == "worker":
        outcome = f"исполнитель получает полную оплату {fmt_money(amount)}"
    elif d.resolution == "employer":
        outcome = "оплата возвращается работодателю"
    else:
        outcome = f"исполнитель получает {fmt_money(amount)}, остаток возвращается работодателю"
    note = f"\nКомментарий: {h(d.resolution_comment)}" if d.resolution_comment else ""
    return f"⚖️ Спор по смене «{h(s.title)}» {s.starts_at:%d.%m} решён: {outcome}.{note}"


SUPPORT_HEADER = "🆘 Обращение №"


def support_to_admins(ticket, user, message, *, new: bool) -> str:
    """Администраторам: новое обращение или сообщение пользователя. Номер в первой строке — по нему бот
    понимает, к какому обращению относится ответ (reply) администратора."""
    who = user.display_name if user else "Пользователь"
    role = {"worker": "исполнитель", "employer": "компания"}.get(getattr(user, "role", ""), "без анкеты")
    phone = f", {user.phone}" if user and user.phone else ""
    head = f"{SUPPORT_HEADER}{ticket.id} · {h(ticket.topic_title)}"
    kind = "Новое обращение" if new else "Новое сообщение в обращении"
    return (f"{head}\n{kind}: <b>{h(ticket.subject)}</b>\n"
            f"От: {h(who)} ({role}{h(phone)}), ID <code>{ticket.user_id}</code>\n\n"
            f"{h(message.body)}\n\n"
            "↩️ Ответьте на это сообщение — ответ уйдёт пользователю в приложение. "
            "Или ответьте в приложении: «Админ → Поддержка».")


def support_reply(ticket, message) -> str:
    return (f"💬 Ответ поддержки по обращению №{ticket.id}\n«{h(ticket.subject)}»\n\n{h(message.body)}\n\n"
            "Ответить можно в приложении: «Профиль → Поддержка».")
