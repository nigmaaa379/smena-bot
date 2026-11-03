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
    fee = (f" (мгновенная выплата, удержано {fmt_money(view.payout.instant_fee)})"
           if view.payout.instant_fee else " (мгновенно)" if view.payout.instant else "")
    return (f"💸 Выплата {fmt_money(view.payout.net)} за смену «{h(view.shift.title)}» "
            f"{view.shift.starts_at:%d.%m} отправлена по СБП{fee}. Проверьте поступление в банке.")


# --- безопасная сделка -----------------------------------------------------------------------

def funding_request(shift, quote) -> str:
    fee = f" + услуги сервиса {fmt_money(quote.fee)}" if quote.fee else ""
    text = (f"💳 Оплатите смену «{h(shift.title)}», чтобы её увидели исполнители.\n"
            f"К оплате: {fmt_money(quote.total)} (оплата {shift.slots} × {fmt_money(shift.pay)}{fee}).\n")
    if quote.vat or quote.guarantee or quote.urgent or quote.insurance:
        text += breakdown_text(quote) + "\n"
    return text + ("\n🛡 Безопасная сделка: деньги хранятся у платёжного партнёра НаСмену. Исполнитель получит оплату "
                   "только после того, как вы подтвердите смену. Неиспользованное вернётся вам.")


def breakdown_text(b) -> str:
    """Расшифровка цены смены (services/pricing.Breakdown)."""
    who = "своя команда" if b.team_only else "резерв по ставке новой пары"
    lines = [f"• Оплата исполнителям: {fmt_money(b.amount)}",
             f"• Комиссия {b.commission_pct:g}% ({who}): {fmt_money(b.commission)}"]
    if b.guarantee:
        lines.append(f"• Гарантия выхода: {fmt_money(b.guarantee)}")
    if b.urgent:
        lines.append(f"• «Срочно»: {fmt_money(b.urgent)}")
    if b.insurance:
        lines.append(f"• Страховка от несчастного случая: {fmt_money(b.insurance)}")
    if b.vat:
        lines.append(f"• НДС на услуги сервиса: {fmt_money(b.vat)}")
    if not b.team_only:
        lines.append("Своей команде комиссия ниже — разницу вернём после смены.")
    return "\n".join(lines)


# --- тарифы, своя команда, перевод в штат ---------------------------------------------------

def team_joined(worker, employer) -> str:
    return f"👥 {h(worker.full_name)} вступил(а) в вашу команду. Новые смены команда видит первой."


def hire_offer(transfer, employer) -> str:
    note = f"\n\n«{h(transfer.message)}»" if transfer.message else ""
    return (f"🤝 {h(employer.display_name)} предлагает вам перейти в штат компании.{note}\n\n"
            "Если согласитесь, компания свяжется с вами для оформления по трудовому договору. "
            "По закону о самозанятых брать смены этой компании как самозанятый после этого будет нельзя.")


def hire_decided(transfer, worker) -> str:
    if transfer.status == "accepted":
        return (f"🤝 {h(worker.full_name)} согласен(на) перейти к вам в штат. Телефон: {h(worker.phone)}. "
                "Оформите трудовой договор — смены через НаСмену ему больше не доступны.")
    refund = f" Плата {fmt_money(transfer.fee)} вернулась на баланс." if transfer.fee else ""
    what = "отказался(лась) от" if transfer.status == "declined" else "не ответил(а) на"
    return f"{h(worker.full_name)} {what} предложение перейти в штат.{refund}"


def tariff_event(event, sub, *, via: str = "balance", card: str = "") -> str:
    if event == "renewed":
        source = f"с карты {h(card)}" if via == "card" else "с баланса"
        return (f"🔄 Тариф «{sub.tariff.title}» продлён до {sub.until:%d.%m.%Y}: "
                f"списано {fmt_money(sub.price_with_vat)} {source}.")
    if event == "downgraded":
        return "Тариф переключён на «Старт»: без абонентской платы, комиссия 15% за новые пары и 6% за свою команду."
    if event == "autopay_failed":
        return (f"⚠️ На балансе не хватило денег, а банк отклонил списание с карты {h(card)}, — компания "
                "переведена на «Старт». Проверьте карту или пополните баланс и подключите тариф снова: /tariff")
    return ("⚠️ Не хватило денег на балансе, чтобы продлить тариф, — компания переведена на «Старт». "
            "Пополните баланс и подключите тариф снова: /tariff")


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
