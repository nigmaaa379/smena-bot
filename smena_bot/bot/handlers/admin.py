"""Администрирование: проверка работодателей, блокировки, статистика."""
from __future__ import annotations

import logging
from html import escape as h

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.filters.callback_data import CallbackData
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ...models import User
from ...services.container import Services
from ...services.errors import DomainError

log = logging.getLogger(__name__)


class AdminCb(CallbackData, prefix="adm"):
    action: str  # verify | reject
    user_id: int


def is_admin(services: Services, user_id: int) -> bool:
    return user_id in services.settings.admin_ids


def employer_card(user: User) -> str:
    return (
        f"🏢 <b>{h(user.company_name or '')}</b>\n"
        f"ИНН: <code>{user.inn}</code>\n"
        f"Контакт: {h(user.full_name)}, {user.phone}\n"
        f"Город: {user.city} ({user.region})\n"
        f"ID: <code>{user.id}</code>"
    )


def verify_kb(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Подтвердить", callback_data=AdminCb(action="verify", user_id=user_id).pack()),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=AdminCb(action="reject", user_id=user_id).pack()),
    ]])


async def safe_send(bot: Bot, chat_id: int, text: str, **kwargs) -> bool:
    """Отправка уведомления, которая не роняет обработку, если пользователь заблокировал бота."""
    try:
        await bot.send_message(chat_id, text, **kwargs)
        return True
    except TelegramAPIError as err:
        log.warning("send to %s failed: %s", chat_id, err)
        return False


async def notify_admins_new_employer(bot: Bot, services: Services, user: User) -> None:
    for admin_id in services.settings.admin_ids:
        await safe_send(bot, admin_id, "🆕 Новая компания на проверку\n\n" + employer_card(user),
                        reply_markup=verify_kb(user.id))


async def admin_decision(call: CallbackQuery, callback_data: AdminCb, services: Services) -> None:
    if not is_admin(services, call.from_user.id):
        await call.answer("Недостаточно прав", show_alert=True)
        return
    try:
        if callback_data.action == "verify":
            user = await services.users.verify_employer(callback_data.user_id)
            await safe_send(call.bot, user.id, "✅ Компания проверена! Теперь можно публиковать смены: «➕ Создать смену».")
            verdict = "✅ Подтверждена"
        else:
            user = await services.users.set_blocked(callback_data.user_id, True)
            await safe_send(call.bot, user.id, "❌ Заявка компании отклонена. Свяжитесь с поддержкой для уточнения.")
            verdict = "❌ Отклонена"
    except DomainError as err:
        await call.answer(err.message, show_alert=True)
        return
    await call.message.edit_text(employer_card(user) + f"\n\n{verdict}")
    await call.answer()


async def pending_employers(message: Message, services: Services) -> None:
    if not is_admin(services, message.from_user.id):
        return
    employers = await services.users.list_unverified_employers()
    if not employers:
        await message.answer("Заявок на проверку нет.")
        return
    for user in employers:
        await message.answer(employer_card(user), reply_markup=verify_kb(user.id))


async def block_user(message: Message, command: CommandObject, services: Services) -> None:
    if not is_admin(services, message.from_user.id):
        return
    if not command.args or not command.args.strip().isdigit():
        await message.answer(f"Использование: /{command.command} <telegram_id>")
        return
    blocked = command.command == "block"
    try:
        user = await services.users.set_blocked(int(command.args.strip()), blocked)
    except DomainError as err:
        await message.answer(err.message)
        return
    await message.answer(f"{'🚫 Заблокирован' if blocked else '✅ Разблокирован'}: {h(user.display_name)} ({user.id})")


def create_router() -> Router:
    router = Router(name="admin")
    router.callback_query.register(admin_decision, AdminCb.filter())
    router.message.register(pending_employers, Command("pending"))
    router.message.register(block_user, Command("block", "unblock"))
    return router
