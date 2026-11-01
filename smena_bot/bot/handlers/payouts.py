"""Заработок исполнителя и выплаты (админ отмечает переводы по СБП)."""
from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)

from ...services.container import Services
from ...services.errors import DomainError
from ...services.payouts import Earnings, PayoutView
from .. import keyboards as kb
from ..states import PayoutBank
from ..texts import fmt_money, h
from .admin import is_admin, safe_send
from .worker import _require_worker

log = logging.getLogger(__name__)
ADMIN_LIST_LIMIT = 20


class BankCb(CallbackData, prefix="bank"):
    pass


class PaidCb(CallbackData, prefix="paid"):
    id: int


def _status_icon(view: PayoutView) -> str:
    return "✅" if view.payout.status == "paid" else "⏳"


def earnings_text(e: Earnings, user) -> str:
    lines = [
        "💰 <b>Заработок</b>",
        "",
        f"⏳ Ожидает выплаты: <b>{fmt_money(e.pending)}</b>",
        f"✅ Выплачено всего: {fmt_money(e.paid)}",
        f"📆 Начислено в этом месяце: {fmt_money(e.month)}",
        f"🏁 Выполнено смен: {e.completed}",
    ]
    if e.recent:
        lines += ["", "<b>Последние начисления</b>"]
        lines += [f"{_status_icon(v)} {v.shift.starts_at:%d.%m} · {h(v.shift.title)} — {fmt_money(v.payout.amount)}"
                  for v in e.recent]
    bank = h(user.payout_bank) if user.payout_bank else "не указан"
    lines += [
        "",
        f"💳 Выплаты по СБП на номер {user.phone}, банк: {bank}.",
        "Начисление появляется после того, как работодатель подтвердит смену.",
    ]
    return "\n".join(lines)


def earnings_kb(user) -> InlineKeyboardMarkup:
    label = "🏦 Изменить банк" if user.payout_bank else "🏦 Указать банк для СБП"
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label, callback_data=BankCb().pack())]])


# --- Исполнитель ---------------------------------------------------------------------

async def show_earnings(message: Message, services: Services) -> None:
    user = await _require_worker(message, services)
    if user is None:
        return
    earnings = await services.payouts.earnings(user.id)
    await message.answer(earnings_text(earnings, user), reply_markup=earnings_kb(user))


async def ask_bank(call: CallbackQuery, state: FSMContext, services: Services) -> None:
    if await _require_worker(call, services) is None:
        return
    await call.answer()
    await state.set_state(PayoutBank.waiting)
    await call.message.answer(
        "Напишите название банка, в который переводить по СБП (например: РНКБ, Генбанк, ПСБ).\n"
        "Номер карты присылать не нужно — перевод идёт по вашему номеру телефона.",
        reply_markup=kb.cancel_kb(),
    )


async def save_bank(message: Message, state: FSMContext, services: Services) -> None:
    try:
        user = await services.users.set_payout_bank(message.from_user.id, message.text)
    except DomainError as err:
        await message.answer(err.message)
        return
    await state.clear()
    await message.answer(f"✅ Банк для выплат: {h(user.payout_bank)}", reply_markup=kb.worker_menu())


async def bank_not_text(message: Message) -> None:
    await message.answer("Напишите название банка текстом.")


# --- Администратор -------------------------------------------------------------------

def admin_line(v: PayoutView) -> str:
    bank = h(v.worker.payout_bank) if v.worker.payout_bank else "банк не указан"
    return (f"#{v.payout.id} · {v.shift.starts_at:%d.%m} {h(v.shift.title)}\n"
            f"   {h(v.worker.full_name)} · {v.worker.phone} · {bank} — <b>{fmt_money(v.payout.amount)}</b>")


async def admin_payouts(message: Message, services: Services) -> None:
    if not is_admin(services, message.from_user.id):
        return
    count, total = await services.payouts.pending_summary()
    if not count:
        await message.answer("Невыплаченных начислений нет.")
        return
    views = await services.payouts.list_pending(limit=ADMIN_LIST_LIMIT)
    head = f"💸 <b>К выплате: {count} на сумму {fmt_money(total)}</b>"
    if count > len(views):
        head += f"\nПоказаны последние {len(views)}. Полный список: /payouts_csv"
    buttons = [[InlineKeyboardButton(text=f"✅ Выплачено #{v.payout.id} — {fmt_money(v.payout.amount)}",
                                     callback_data=PaidCb(id=v.payout.id).pack())] for v in views]
    await message.answer(head + "\n\n" + "\n".join(admin_line(v) for v in views),
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


async def admin_mark_paid(call: CallbackQuery, callback_data: PaidCb, services: Services) -> None:
    try:
        view = await services.payouts.mark_paid(call.from_user.id, callback_data.id)
    except DomainError as err:
        await call.answer(err.message, show_alert=True)
        return
    log.info("payout paid id=%s by=%s", view.payout.id, call.from_user.id)
    await call.answer("Отмечено")
    await call.message.answer(f"✅ Выплата #{view.payout.id} отмечена: {h(view.worker.full_name)}, "
                              f"{fmt_money(view.payout.amount)}.")
    await safe_send(
        call.bot, view.worker.id,
        f"💸 Выплата {fmt_money(view.payout.amount)} за смену «{h(view.shift.title)}» "
        f"{view.shift.starts_at:%d.%m} отправлена по СБП. Проверьте поступление в банке.",
    )


async def admin_payouts_csv(message: Message, services: Services) -> None:
    if not is_admin(services, message.from_user.id):
        return
    data, count = await services.payouts.export_pending_csv(message.from_user.id)
    if not count:
        await message.answer("Невыплаченных начислений нет.")
        return
    name = f"payouts_{services.clock.now():%Y%m%d_%H%M}.csv"
    await message.answer_document(BufferedInputFile(data, filename=name),
                                  caption=f"Реестр к выплате: {count} шт. Файл содержит персональные данные.")


def create_router() -> Router:
    router = Router(name="payouts")
    router.message.register(show_earnings, F.text == kb.BTN_EARNINGS)
    router.callback_query.register(ask_bank, BankCb.filter())
    router.message.register(save_bank, PayoutBank.waiting, F.text)
    router.message.register(bank_not_text, PayoutBank.waiting)
    router.message.register(admin_payouts, Command("payouts"))
    router.message.register(admin_payouts_csv, Command("payouts_csv"))
    router.callback_query.register(admin_mark_paid, PaidCb.filter())
    return router
