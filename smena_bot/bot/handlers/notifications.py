"""Рассылки: новые смены подписчикам города."""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot

from ...models import Shift
from ...services.container import Services
from .. import keyboards as kb
from ..texts import shift_card
from .admin import safe_send

log = logging.getLogger(__name__)
BROADCAST_DELAY_S = 0.05  # ~20 сообщений в секунду — ниже лимита Telegram (30/с)
_background: set[asyncio.Task] = set()


def spawn(coro) -> asyncio.Task:
    """Запускает рассылку в фоне, чтобы не задерживать ответ пользователю."""
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


async def drain() -> None:
    """Дождаться всех фоновых рассылок (для тестов и корректной остановки)."""
    while _background:
        await asyncio.gather(*list(_background), return_exceptions=True)


async def broadcast_new_shift(bot: Bot, services: Services, shift: Shift) -> int:
    employer = await services.users.get(shift.employer_id)
    text = "🆕 Новая смена в вашем городе\n\n" + shift_card(shift, employer=employer)
    sent = 0
    for worker_id in await services.users.worker_ids_for_city(shift.city):
        if await safe_send(bot, worker_id, text, reply_markup=kb.shift_details_kb(shift.id)):
            sent += 1
        await asyncio.sleep(BROADCAST_DELAY_S)
    log.info("shift %s broadcast to %s workers", shift.id, sent)
    return sent
