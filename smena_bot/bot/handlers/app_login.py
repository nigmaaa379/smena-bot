"""Подтверждение входа в iOS-приложение: deep-link `/start login_<id>` → кнопка «Войти»."""
from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.filters import CommandObject, CommandStart
from aiogram.filters.callback_data import CallbackData
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ...services.container import Services

log = logging.getLogger(__name__)

LOGIN_PREFIX = "login_"
LOGIN_ARGS = rf"^{LOGIN_PREFIX}[A-Za-z0-9_-]{{20,40}}$"

CONFIRM_TEXT = (
    "📱 Вход в приложение «насмену»\n\n"
    "Подтвердите, если это вы входите в приложение на своём телефоне.\n"
    "Если вы не начинали вход — нажмите «Отклонить» и никому не пересылайте ссылки для входа."
)
EXPIRED_TEXT = "Ссылка для входа устарела. Откройте приложение и нажмите «Войти через Telegram» ещё раз."


class AppLoginCb(CallbackData, prefix="applogin"):
    id: str
    ok: bool


def confirm_kb(login_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Войти", callback_data=AppLoginCb(id=login_id, ok=True).pack()),
        InlineKeyboardButton(text="Отклонить", callback_data=AppLoginCb(id=login_id, ok=False).pack()),
    ]])


async def login_link(message: Message, command: CommandObject, services: Services) -> None:
    login_id = command.args[len(LOGIN_PREFIX):]
    if not await services.auth.is_pending(login_id):
        await message.answer(EXPIRED_TEXT)
        return
    await message.answer(CONFIRM_TEXT, reply_markup=confirm_kb(login_id))


async def login_decision(call: CallbackQuery, callback_data: AppLoginCb, services: Services) -> None:
    if callback_data.ok:
        sender = call.from_user
        display = f"@{sender.username}" if sender.username else (sender.full_name or "")
        decided = await services.auth.approve(callback_data.id, sender.id, display)
    else:
        decided = await services.auth.deny(callback_data.id, call.from_user.id)
    if not decided:
        await call.answer()
        await call.message.edit_text(EXPIRED_TEXT)
        return
    log.info("app login %s by=%s", "approved" if callback_data.ok else "denied", call.from_user.id)
    await call.answer()
    if callback_data.ok:
        await call.message.edit_text("✅ Вход подтверждён. Вернитесь в приложение «насмену».")
    else:
        await call.message.edit_text("Вход отклонён. Если это были не вы — просто игнорируйте такие ссылки.")


def create_router() -> Router:
    router = Router(name="app_login")
    router.message.register(login_link, CommandStart(deep_link=True, magic=F.args.regexp(LOGIN_ARGS)))
    router.callback_query.register(login_decision, AppLoginCb.filter())
    return router
