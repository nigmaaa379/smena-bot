from __future__ import annotations

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage

from ..services.container import Services
from .handlers import admin, attendance, employer, payouts, ratings, start, worker


def build_dispatcher(services: Services) -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage(), services=services)
    # Порядок важен: команды и меню раньше «ловушек» свободного текста.
    dp.include_routers(admin.create_router(), start.create_router(), employer.create_router(), worker.create_router(),
                       attendance.create_router(), payouts.create_router(), ratings.create_router())
    return dp


def build_bot(token: str, **kwargs) -> Bot:
    return Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML), **kwargs)
