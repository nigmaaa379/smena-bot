"""Точка входа: `python -m smena_bot`."""
from __future__ import annotations

import asyncio
import logging
import os

from aiogram import Bot
from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault

from .bot.app import build_bot, build_dispatcher
from .bot.handlers import notifications
from .bot.scheduler import Scheduler
from .clock import Clock
from .config import Settings
from .db import Database
from .services.container import Services

log = logging.getLogger("smena_bot")

USER_COMMANDS = [
    BotCommand(command="start", description="Главное меню"),
    BotCommand(command="help", description="Как это работает"),
    BotCommand(command="cancel", description="Отменить ввод"),
    BotCommand(command="delete_me", description="Удалить аккаунт и данные"),
]
ADMIN_COMMANDS = USER_COMMANDS + [
    BotCommand(command="admin", description="Команды администратора"),
    BotCommand(command="pending", description="Компании на проверке"),
    BotCommand(command="payouts", description="Начисления к выплате"),
    BotCommand(command="payouts_csv", description="Реестр выплат CSV"),
    BotCommand(command="stats", description="Статистика"),
]


async def set_commands(bot: Bot, settings: Settings) -> None:
    await bot.set_my_commands(USER_COMMANDS, scope=BotCommandScopeDefault())
    for admin_id in settings.admin_ids:
        try:
            await bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=admin_id))
        except Exception:  # админ ещё не писал боту — не критично
            log.warning("cannot set admin commands for %s", admin_id)


async def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = Settings.from_env()
    if not settings.admin_ids:
        log.warning("ADMIN_IDS пуст — некому проверять компании и отмечать выплаты")
    db = Database(settings.db_path)
    await db.connect()
    services = Services.build(db, Clock(settings.timezone), settings)
    bot = build_bot(settings.bot_token)
    dp = build_dispatcher(services)
    scheduler = Scheduler(bot, services)
    try:
        await set_commands(bot, settings)
        scheduler.start()
        log.info("bot started")
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types(), handle_signals=True)
    finally:
        await scheduler.stop()
        await notifications.drain()
        await db.close()
        await bot.session.close()
        log.info("bot stopped")


if __name__ == "__main__":
    asyncio.run(main())
