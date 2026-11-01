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
