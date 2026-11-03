"""Исполнитель: поиск смен, запись, мои смены, отмена записи."""
from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from ...categories import CATEGORIES
from ...regions import REGIONS, is_supported_city
from ...services.container import Services
from ...services.errors import DomainError
from .. import keyboards as kb
from .. import messages
from . import notifications
from ..texts import fmt_money, shift_card, h
from .admin import safe_send

log = logging.getLogger(__name__)
PAGE_SIZE = 6

STATUS_LABELS = {
    "booked": "✅ Вы записаны",
    "checked_in": "🟢 На смене",
    "checked_out": "⏳ Ждёт подтверждения работодателя",
}


async def _require_worker(event, services: Services):
    user = await services.users.get(event.from_user.id)
    if user is None or not user.is_worker:
        text = "Эта функция доступна исполнителям. Зарегистрируйтесь: /start"
        if isinstance(event, CallbackQuery):
            await event.answer(text, show_alert=True)
        else:
            await event.answer(text)
        return None
    return user


# --- Поиск ----------------------------------------------------------------------

async def _render_search(services: Services, city: str, cat: str, page: int, viewer_id: int | None = None):
    category = None if cat == "-" else cat
    priority = viewer_id is not None and await services.team.is_reliable(viewer_id)
    shifts = await services.shifts.list_open(city, category=category, limit=PAGE_SIZE + 1, offset=page * PAGE_SIZE,
                                             viewer_id=viewer_id, priority=priority)
    has_more = len(shifts) > PAGE_SIZE
    shifts = shifts[:PAGE_SIZE]
    title = f"🔍 Смены: <b>{city}</b>"
    if category:
        title += f" · {CATEGORIES[category]}"
    builder = InlineKeyboardBuilder()
    for shift in shifts:
        mark = "🔥 " if shift.urgent else "👥 " if shift.audience == "team" else ""
        label = f"{mark}{shift.starts_at:%d.%m %H:%M} · {fmt_money(shift.pay)} · {shift.title}"
        builder.row(InlineKeyboardButton(text=label[:64], callback_data=kb.ShiftCb(id=shift.id, page=page).pack()))
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="‹ Назад", callback_data=kb.SearchCb(city=city, cat=cat, page=page - 1).pack()))
    if has_more:
        nav.append(InlineKeyboardButton(text="Ещё ›", callback_data=kb.SearchCb(city=city, cat=cat, page=page + 1).pack()))
    if nav:
        builder.row(*nav)
    builder.row(
        InlineKeyboardButton(text="🗂 Категория", callback_data=kb.SearchMenuCb(city=city, what="cat").pack()),
        InlineKeyboardButton(text="📍 Город", callback_data=kb.SearchMenuCb(city=city, what="city").pack()),
    )
    if not shifts:
        text = title + "\n\nСвободных смен пока нет. Мы пришлём уведомление, когда появятся новые."
    else:
        text = title + "\n\nВыберите смену:"
    return text, builder.as_markup()


async def find_shifts(message: Message, services: Services) -> None:
    user = await _require_worker(message, services)
    if user is None:
        return
    text, markup = await _render_search(services, user.city, "-", 0, user.id)
    await message.answer(text, reply_markup=markup)


async def search_page(call: CallbackQuery, callback_data: kb.SearchCb, services: Services) -> None:
    await call.answer()
    if not is_supported_city(callback_data.city):
        return
    cat = callback_data.cat if callback_data.cat in CATEGORIES else "-"
    text, markup = await _render_search(services, callback_data.city, cat, max(callback_data.page, 0),
                                        call.from_user.id)
    await call.message.edit_text(text, reply_markup=markup)


async def search_menu(call: CallbackQuery, callback_data: kb.SearchMenuCb) -> None:
    await call.answer()
    builder = InlineKeyboardBuilder()
    if callback_data.what == "cat":
        builder.button(text="Все категории", callback_data=kb.SearchCb(city=callback_data.city))
        for code, title in CATEGORIES.items():
            builder.button(text=title, callback_data=kb.SearchCb(city=callback_data.city, cat=code))
        builder.adjust(1)
        await call.message.edit_text("Выберите категорию:", reply_markup=builder.as_markup())
    else:
        await call.message.edit_text("Выберите регион:", reply_markup=kb.regions_kb("srch"))


async def search_region(call: CallbackQuery, callback_data: kb.RegionCb) -> None:
    await call.answer()
    if callback_data.region not in REGIONS:
        await call.message.edit_text("Выберите регион:", reply_markup=kb.regions_kb("srch"))
        return
    await call.message.edit_text("Выберите город:", reply_markup=kb.cities_kb("srch", callback_data.region))


async def search_city(call: CallbackQuery, callback_data: kb.CityCb, services: Services) -> None:
    await call.answer()
    if not is_supported_city(callback_data.city):
        return
    text, markup = await _render_search(services, callback_data.city, "-", 0, call.from_user.id)
    await call.message.edit_text(text, reply_markup=markup)


# --- Карточка смены и запись -------------------------------------------------------

async def show_shift(call: CallbackQuery, callback_data: kb.ShiftCb, services: Services) -> None:
    shift = await services.shifts.get(callback_data.id)
    if shift is None:
        await call.answer("Смена не найдена", show_alert=True)
        return
    await call.answer()
    employer = await services.users.get(shift.employer_id)
    rows = []
    if shift.status == "open" and shift.free_slots > 0:
        rows.append([InlineKeyboardButton(text="✅ Записаться", callback_data=kb.BookCb(shift_id=shift.id).pack())])
    elif shift.status != "open":
        rows.append([InlineKeyboardButton(text="Смена отменена", callback_data=kb.SearchCb(city=shift.city).pack())])
    if callback_data.page >= 0:
        rows.append([InlineKeyboardButton(text="← К списку", callback_data=kb.SearchCb(city=shift.city, page=callback_data.page).pack())])
    await call.message.answer(shift_card(shift, employer=employer), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await call.bot.send_location(call.from_user.id, latitude=shift.lat, longitude=shift.lon)


async def book_shift(call: CallbackQuery, callback_data: kb.BookCb, services: Services) -> None:
    user = await _require_worker(call, services)
    if user is None:
        return
    try:
        booking = await services.bookings.book(user.id, callback_data.shift_id)
    except DomainError as err:
        await call.answer(err.message, show_alert=True)
        return
    await call.answer("Вы записаны!")
    shift = await services.shifts.require(booking.shift_id)
    log.info("booking %s: worker=%s shift=%s", booking.id, user.id, shift.id)
    await call.message.edit_reply_markup(reply_markup=None)
    await call.message.answer(
        f"🎉 Вы записаны на смену «{h(shift.title)}» {shift.starts_at:%d.%m в %H:%M}.\n\n"
        f"Напомним за 2 часа до начала. На месте нажмите «Я на месте» в разделе «{kb.BTN_MY_SHIFTS}».\n"
        f"Бесплатная отмена — не позже чем за {services.settings.free_cancel_hours} ч до начала.",
        reply_markup=kb.worker_menu(),
    )
    await safe_send(call.bot, shift.employer_id, messages.shift_booked(shift, user))


# --- Мои смены ----------------------------------------------------------------------

def booking_actions(booking_id: int, status: str) -> InlineKeyboardMarkup | None:
    """Кнопки действий по записи. Расширяется в модуле отметок на смене."""
    from .attendance import attendance_buttons

    rows = attendance_buttons(booking_id, status)
    if status == "booked":
        rows.append([InlineKeyboardButton(text="Отменить запись", callback_data=kb.CancelBookingCb(id=booking_id).pack())])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def my_shifts(message: Message, services: Services) -> None:
    user = await _require_worker(message, services)
    if user is None:
        return
    views = await services.bookings.list_for_worker(user.id)
    if not views:
        await message.answer(f"У вас нет активных записей. Нажмите «{kb.BTN_FIND}».")
        return
    for view in views:
        employer = await services.users.get(view.shift.employer_id)
        text = STATUS_LABELS.get(view.booking.status, view.booking.status) + "\n\n" + shift_card(view.shift, employer=employer, show_slots=False)
        if employer is not None and await services.team.contacts_open(employer.id, user.id, view.shift):
            text += f"\n📞 {employer.phone}"
        elif employer is not None:
            text += "\n📵 Телефон компании откроется за 2 часа до начала смены."
        await message.answer(text, reply_markup=booking_actions(view.booking.id, view.booking.status))


async def cancel_booking(call: CallbackQuery, callback_data: kb.CancelBookingCb, services: Services) -> None:
    if not callback_data.confirm:
        try:
            booking = await services.bookings.require_own(call.from_user.id, callback_data.id)
            shift = await services.shifts.require(booking.shift_id)
        except DomainError as err:
            await call.answer(err.message, show_alert=True)
            return
        await call.answer()
        hours_left = (shift.starts_at - services.clock.now()).total_seconds() / 3600
        warning = ""
        if hours_left < services.settings.free_cancel_hours:
            warning = (f"\n\n⚠️ До начала меньше {services.settings.free_cancel_hours} ч — отмена будет "
                       f"считаться поздней, вы получите штраф. {services.settings.max_strikes} штрафа — блокировка.")
        await call.message.answer(
            f"Отменить запись на «{h(shift.title)}» {shift.starts_at:%d.%m %H:%M}?{warning}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Да, отменить", callback_data=kb.CancelBookingCb(id=callback_data.id, confirm=True).pack()),
                InlineKeyboardButton(text="Нет", callback_data=kb.CancelBookingCb(id=0).pack()),
            ]]),
        )
        return
    try:
        result = await services.bookings.cancel_by_worker(call.from_user.id, callback_data.id)
    except DomainError as err:
        await call.answer(err.message, show_alert=True)
        return
    await call.answer("Запись отменена")
    note = ""
    if result.late:
        note = f"\n⚠️ Поздняя отмена: штраф {result.worker.strikes}/{services.settings.max_strikes}."
        if result.worker.blocked:
            note += "\n🚫 Аккаунт заблокирован. Напишите в поддержку."
    await call.message.edit_text(f"Запись на «{h(result.shift.title)}» отменена.{note}")
    await safe_send(call.bot, result.shift.employer_id, messages.booking_cancelled(result))
    if result.late and result.shift.guarantee:
        notifications.spawn(notifications.guarantee_replacement(call.bot, services, result.shift))


async def cancel_booking_noop(call: CallbackQuery) -> None:
    await call.answer("Запись сохранена")
    await call.message.delete()


def create_router() -> Router:
    router = Router(name="worker")
    router.message.register(find_shifts, F.text == kb.BTN_FIND)
    router.message.register(my_shifts, F.text == kb.BTN_MY_SHIFTS)
    router.callback_query.register(search_page, kb.SearchCb.filter())
    router.callback_query.register(search_menu, kb.SearchMenuCb.filter())
    router.callback_query.register(search_region, kb.RegionCb.filter(F.scope == "srch"))
    router.callback_query.register(search_city, kb.CityCb.filter(F.scope == "srch"))
    router.callback_query.register(show_shift, kb.ShiftCb.filter())
    router.callback_query.register(book_shift, kb.BookCb.filter())
    router.callback_query.register(cancel_booking_noop, kb.CancelBookingCb.filter(F.id == 0))
    router.callback_query.register(cancel_booking, kb.CancelBookingCb.filter())
    return router
