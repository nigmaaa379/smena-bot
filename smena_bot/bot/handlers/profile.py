"""Профиль: смена города, уведомления, история смен, удаление аккаунта."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ...models import User
from ...services import pricing
from ...services.container import Services
from ...services.errors import DomainError
from .. import keyboards as kb
from ..texts import fmt_money, h, profile_text, tax_text

HISTORY_LIMIT = 10
HISTORY_STATUS = {
    "booked": "✅ записан",
    "checked_in": "🟢 на смене",
    "checked_out": "⏳ ждёт подтверждения",
    "completed": "🏁 выполнена",
    "no_show": "🚫 невыход",
    "late_cancel": "⚠️ поздняя отмена",
    "cancelled": "↩️ отменена вами",
    "shift_cancelled": "❌ отменена работодателем",
}


class ProfileCb(CallbackData, prefix="pf"):
    action: str  # city | notify | history | delete


class DeleteCb(CallbackData, prefix="del"):
    confirm: bool


def _btn(text: str, action: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=ProfileCb(action=action).pack())


def profile_kb(user: User) -> InlineKeyboardMarkup:
    rows = []
    if user.is_worker:
        notify = "🔕 Выключить уведомления" if user.notify_new else "🔔 Включить уведомления"
        instant = "⚡ Мгновенные выплаты: вкл" if user.instant_payouts else "⚡ Мгновенные выплаты: выкл"
        rows += [[_btn("📍 Сменить город", "city"), _btn(notify, "notify")],
                 [_btn("📜 История смен", "history"), _btn("👥 Команды и уровень", "teams")],
                 [_btn(instant, "instant")]]
    else:
        rows.append([_btn("💼 Тариф", "tariff"), _btn("👥 Своя команда", "team")])
    rows.append([_btn("🗑 Удалить аккаунт", "delete")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def delete_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🗑 Да, удалить мои данные", callback_data=DeleteCb(confirm=True).pack()),
        InlineKeyboardButton(text="Нет", callback_data=DeleteCb(confirm=False).pack()),
    ]])


DELETE_WARNING = ("Удалить аккаунт? Имя, телефон, ИНН и реквизиты будут обезличены, "
                  "история смен сохранится без персональных данных. Действие необратимо.")


async def show_profile(message: Message, services: Services) -> None:
    user = await services.users.get(message.from_user.id)
    if user is None:
        await message.answer("Сначала зарегистрируйтесь: /start")
        return
    await message.answer(profile_text(user), reply_markup=profile_kb(user))


async def tax_status(message: Message, services: Services) -> None:
    """/tax — проверить статус самозанятого снова (например, после регистрации в «Мой налог»)."""
    user = await services.users.get(message.from_user.id)
    if user is None or not user.is_worker:
        await message.answer("Статус самозанятого проверяется у исполнителей. Сначала зарегистрируйтесь: /start")
        return
    user = await services.tax.check(user.id, force=False)
    await message.answer(tax_text(user))


async def profile_action(call: CallbackQuery, callback_data: ProfileCb, services: Services) -> None:
    user = await services.users.get(call.from_user.id)
    if user is None:
        await call.answer("Сначала зарегистрируйтесь: /start", show_alert=True)
        return
    action = callback_data.action
    if action == "delete":
        await call.answer()
        await call.message.answer(DELETE_WARNING, reply_markup=delete_confirm_kb())
        return
    if action in ("tariff", "team") and user.is_employer:
        from .team import team_text, tariff_kb, tariff_text

        await call.answer()
        if action == "tariff":
            await call.message.answer(tariff_text(services, user), reply_markup=tariff_kb(user))
        else:
            text, markup = await team_text(services, user, call.bot)
            await call.message.answer(text, reply_markup=markup, disable_web_page_preview=True)
        return
    if not user.is_worker:
        await call.answer("Недоступно для компаний", show_alert=True)
        return
    if action == "teams":
        from .team import worker_teams_text

        await call.answer()
        text, markup = await worker_teams_text(services, user)
        await call.message.answer(text, reply_markup=markup)
        return
    if action == "instant":
        await services.users.set_instant_payouts(user.id, not user.instant_payouts)
        user = await services.users.require(user.id)
        free = (await services.team.level(user)).instant_free
        fee = "бесплатно для «Надёжных»" if free else f"{pricing.INSTANT_PAYOUT_PCT}% от суммы"
        await call.answer(f"Мгновенные выплаты включены: {fee}" if user.instant_payouts
                          else "Обычные выплаты: без удержаний, на следующий день", show_alert=True)
        await call.message.edit_text(profile_text(user), reply_markup=profile_kb(user))
        return
    if action == "city":
        await call.answer()
        await call.message.answer("Выберите регион:", reply_markup=kb.regions_kb("prof"))
    elif action == "notify":
        await services.users.set_notify(user.id, not user.notify_new)
        user = await services.users.require(user.id)
        await call.answer("Уведомления включены" if user.notify_new else "Уведомления выключены")
        await call.message.edit_text(profile_text(user), reply_markup=profile_kb(user))
    elif action == "history":
        await call.answer()
        views = await services.bookings.list_for_worker(user.id, active_only=False, limit=HISTORY_LIMIT)
        if not views:
            await call.message.answer("История пуста — вы ещё не записывались на смены.")
            return
        lines = [f"{v.shift.starts_at:%d.%m.%y} · {h(v.shift.title)} · {fmt_money(v.shift.pay)} — "
                 f"{HISTORY_STATUS.get(v.booking.status, v.booking.status)}" for v in views]
        await call.message.answer(f"📜 <b>Последние {len(views)} смен</b>\n\n" + "\n".join(lines))
    else:
        await call.answer()


async def profile_region(call: CallbackQuery, callback_data: kb.RegionCb) -> None:
    await call.answer()
    markup = kb.regions_kb("prof") if callback_data.region == "*" else kb.cities_kb("prof", callback_data.region)
    await call.message.edit_reply_markup(reply_markup=markup)


async def profile_city(call: CallbackQuery, callback_data: kb.CityCb, services: Services) -> None:
    user = await services.users.get(call.from_user.id)
    if user is None or not user.is_worker:
        await call.answer("Недоступно", show_alert=True)
        return
    try:
        user = await services.users.set_city(user.id, callback_data.city)  # город проверяется в сервисе
    except DomainError as err:
        await call.answer(err.message, show_alert=True)
        return
    await call.answer("Город изменён")
    await call.message.edit_text(f"📍 Ваш город: {user.city} ({user.region}). Поиск и уведомления — по нему.")


async def ask_delete(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(DELETE_WARNING, reply_markup=delete_confirm_kb())


async def confirm_delete(call: CallbackQuery, callback_data: DeleteCb, state: FSMContext, services: Services) -> None:
    if not callback_data.confirm:
        await call.answer("Отменено")
        await call.message.edit_text("Аккаунт не удалён.")
        return
    await state.clear()
    try:
        await services.users.delete_account(call.from_user.id)
    except DomainError as err:
        await call.answer(err.message, show_alert=True)
        return
    await call.answer()
    await call.message.answer(
        "Согласие отозвано, персональные данные удалены. Чтобы снова пользоваться сервисом — /start",
        reply_markup=kb.REMOVE,
    )


def create_router() -> Router:
    router = Router(name="profile")
    router.message.register(show_profile, F.text == kb.BTN_PROFILE)
    router.message.register(ask_delete, Command("delete_me"))
    router.message.register(tax_status, Command("tax"))
    router.callback_query.register(profile_action, ProfileCb.filter())
    router.callback_query.register(profile_region, kb.RegionCb.filter(F.scope == "prof"))
    router.callback_query.register(profile_city, kb.CityCb.filter(F.scope == "prof"))
    router.callback_query.register(confirm_delete, DeleteCb.filter())
    return router
