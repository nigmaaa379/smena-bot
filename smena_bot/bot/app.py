from __future__ import annotations

import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import ErrorEvent

from ..services.container import Services
from .handlers import admin, app_login, attendance, employer, payouts, profile, ratings, start, team, worker
from .middlewares import ThrottlingMiddleware

log = logging.getLogger(__name__)


async def on_error(event: ErrorEvent) -> bool:
    """Логируем исключение, пользователю — нейтральный ответ без внутренних деталей."""
    log.exception("unhandled error in update %s", event.update.update_id, exc_info=event.exception)
    update = event.update
    try:
        if update.callback_query is not None:
            await update.callback_query.answer("Что-то пошло не так. Попробуйте ещё раз.", show_alert=True)
        elif update.message is not None:
            await update.message.answer("Что-то пошло не так. Попробуйте ещё раз или нажмите /start.")
    except Exception:  # не даём ошибке ответа замаскировать исходную
        log.exception("failed to report error to user")
    return True


def build_dispatcher(services: Services, *, throttle_limit: int = 20, throttle_window_s: float = 10.0) -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage(), services=services)
    admin.set_chat_resolver(services.accounts.telegram_chat)
    admin.set_pusher(services.push.send_text)
    throttling = ThrottlingMiddleware(throttle_limit, throttle_window_s, exempt=services.settings.admin_ids)
    dp.message.outer_middleware(throttling)
    dp.callback_query.outer_middleware(throttling)
    dp.errors.register(on_error)
    # Порядок важен: команды и меню раньше «ловушек» свободного текста.
    # Вход в приложение — раньше общего /start, иначе deep-link откроет главное меню.
    dp.include_routers(app_login.create_router(), team.create_router(), admin.create_router(), start.create_router(),
                       profile.create_router(),
                       employer.create_router(), worker.create_router(), attendance.create_router(),
                       payouts.create_router(), ratings.create_router())
    return dp


def build_bot(token: str, **kwargs) -> Bot:
    return Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML), **kwargs)
