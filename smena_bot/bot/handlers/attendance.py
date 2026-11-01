"""Отметки на смене: «Я на месте», «Завершить смену», подтверждение и невыход."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta

from aiogram import F, Router
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ...config import Settings
from ...services.container import Services
from ...services.errors import DomainError
from .. import keyboards as kb
from ..states import CheckIn
from ..texts import fmt_money, h
from .admin import safe_send

log = logging.getLogger(__name__)
CODE_RE = re.compile(r"^\s*\d{4}\s*$")


class CheckInCb(CallbackData, prefix="ci"):
    id: int


class CheckOutCb(CallbackData, prefix="co"):
    id: int


class ConfirmCb(CallbackData, prefix="cf"):
    id: int


class NoShowCb(CallbackData, prefix="ns"):
    id: int


def attendance_buttons(booking_id: int, status: str) -> list[list[InlineKeyboardButton]]:
    if status == "booked":
        return [[InlineKeyboardButton(text="📍 Я на месте", callback_data=CheckInCb(id=booking_id).pack())]]
    if status == "checked_in":
        return [[InlineKeyboardButton(text="🏁 Завершить смену", callback_data=CheckOutCb(id=booking_id).pack())]]
    return []


def _short(name: str) -> str:
    parts = name.split()
    return " ".join(parts[:2])[:24]


def employer_attendance_buttons(shift, roster, now: datetime, settings: Settings) -> list[list[InlineKeyboardButton]]:
    rows = []
    window_closed = now > shift.starts_at + timedelta(minutes=settings.checkin_after_min)
    for item in roster:
        status = item.booking.status
        if status in ("checked_in", "checked_out"):
            rows.append([InlineKeyboardButton(
                text=f"✅ Подтвердить: {_short(item.worker.full_name)}",
                callback_data=ConfirmCb(id=item.booking.id).pack(),
            )])
        elif status == "booked" and window_closed:
            rows.append([InlineKeyboardButton(
                text=f"🚫 Не вышел: {_short(item.worker.full_name)}",
                callback_data=NoShowCb(id=item.booking.id).pack(),
            )])
    return rows


# --- Исполнитель ----------------------------------------------------------------

async def start_check_in(call: CallbackQuery, callback_data: CheckInCb, state: FSMContext, services: Services) -> None:
    try:
        booking = await services.bookings.require_own(call.from_user.id, callback_data.id)
    except DomainError as err:
        await call.answer(err.message, show_alert=True)
        return
    if booking.status != "booked":
        await call.answer("По этой записи отметка недоступна.", show_alert=True)
        return
    await call.answer()
    await state.set_state(CheckIn.waiting)
    await state.update_data(booking_id=booking.id)
    await call.message.answer(
        "Отправьте геопозицию кнопкой ниже 📍 — она должна совпасть с адресом смены.\n"
        "Не получается? Попросите у работодателя 4-значный код и отправьте его сюда.",
        reply_markup=kb.location_kb(),
    )


async def _after_check_in(message: Message, state: FSMContext, result) -> None:
    await state.clear()
    log.info("check-in booking=%s", result.booking.id)
    await message.answer(
        f"🟢 Вы на смене «{h(result.shift.title)}». Хорошей работы!\n"
        f"Когда закончите — нажмите «🏁 Завершить смену» в «{kb.BTN_MY_SHIFTS}».",
        reply_markup=kb.worker_menu(),
    )
    await safe_send(message.bot, result.shift.employer_id,
                    f"🟢 {h(result.worker.full_name)} отметился на смене «{h(result.shift.title)}» "
                    f"в {result.booking.checkin_at:%H:%M}.")


async def check_in_location(message: Message, state: FSMContext, services: Services) -> None:
    if message.forward_origin is not None:
        await message.answer("Пересланная геопозиция не подходит — отправьте свою кнопкой «📍 Отправить геопозицию».")
        return
    data = await state.get_data()
    try:
        result = await services.attendance.check_in_by_location(
            message.from_user.id, data["booking_id"], message.location.latitude, message.location.longitude
        )
    except DomainError as err:
        await message.answer(err.message)
        return
    await _after_check_in(message, state, result)


async def check_in_code(message: Message, state: FSMContext, services: Services) -> None:
    data = await state.get_data()
    try:
        result = await services.attendance.check_in_by_code(message.from_user.id, data["booking_id"], message.text)
    except DomainError as err:
        await message.answer(err.message)
        return
    await _after_check_in(message, state, result)


async def check_in_hint(message: Message) -> None:
    await message.answer("Отправьте геопозицию кнопкой ниже или 4-значный код от работодателя.", reply_markup=kb.location_kb())


async def check_out(call: CallbackQuery, callback_data: CheckOutCb, services: Services) -> None:
    try:
        result = await services.attendance.check_out(call.from_user.id, callback_data.id)
    except DomainError as err:
        await call.answer(err.message, show_alert=True)
        return
    await call.answer("Смена завершена")
    await call.message.edit_text(
        f"🏁 Смена «{h(result.shift.title)}» завершена в {result.booking.checkout_at:%H:%M}.\n"
        "Ждём подтверждения работодателя — после него выплата встанет в очередь."
    )
    await safe_send(
        call.bot, result.shift.employer_id,
        f"🏁 {h(result.worker.full_name)} завершил смену «{h(result.shift.title)}». Подтвердите выполнение:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="✅ Подтвердить смену", callback_data=ConfirmCb(id=result.booking.id).pack())]]),
    )


# --- Работодатель --------------------------------------------------------------

async def confirm(call: CallbackQuery, callback_data: ConfirmCb, services: Services) -> None:
    try:
        result = await services.attendance.confirm(call.from_user.id, callback_data.id)
    except DomainError as err:
        await call.answer(err.message, show_alert=True)
        return
    await call.answer("Смена подтверждена")
    await call.message.answer(f"✅ Смена {h(result.worker.full_name)} подтверждена. Оцените исполнителя:",
                              reply_markup=_rating_kb(result.booking.id))
    await safe_send(
        call.bot, result.worker.id,
        f"✅ Работодатель подтвердил смену «{h(result.shift.title)}».\n"
        f"💰 К выплате: {fmt_money(result.shift.pay)} — смотрите «{kb.BTN_EARNINGS}».\nОцените работодателя:",
        reply_markup=_rating_kb(result.booking.id),
    )


async def no_show(call: CallbackQuery, callback_data: NoShowCb, services: Services) -> None:
    try:
        result = await services.attendance.mark_no_show(call.from_user.id, callback_data.id)
    except DomainError as err:
        await call.answer(err.message, show_alert=True)
        return
    await call.answer("Отмечен невыход")
    await call.message.answer(f"🚫 {h(result.worker.full_name)}: невыход зафиксирован.")
    await notify_no_show(call.bot, services, result)


async def notify_no_show(bot, services: Services, result) -> None:
    worker = await services.users.get(result.worker.id)
    text = (f"🚫 Вы не отметились на смене «{h(result.shift.title)}» {result.shift.starts_at:%d.%m %H:%M}. "
            f"Засчитан невыход: штраф {worker.strikes}/{services.settings.max_strikes}.")
    if worker.blocked:
        text += "\nАккаунт заблокирован. Напишите в поддержку, если это ошибка."
    await safe_send(bot, worker.id, text)


def _rating_kb(booking_id: int) -> InlineKeyboardMarkup | None:
    from .ratings import rating_kb  # клавиатура оценок живёт в модуле рейтингов

    return rating_kb(booking_id)


def create_router() -> Router:
    router = Router(name="attendance")
    router.callback_query.register(start_check_in, CheckInCb.filter())
    router.message.register(check_in_location, CheckIn.waiting, F.location)
    router.message.register(check_in_code, CheckIn.waiting, F.text.regexp(CODE_RE))
    router.message.register(check_in_hint, CheckIn.waiting)
    router.callback_query.register(check_out, CheckOutCb.filter())
    router.callback_query.register(confirm, ConfirmCb.filter())
    router.callback_query.register(no_show, NoShowCb.filter())
    return router
