"""Рассылки: новые смены подписчикам города."""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot

from ...models import Shift
from ...services.container import Services
from .. import keyboards as kb
from ..texts import h, shift_card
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


HEADERS = {
    "first": "🆕 Новая смена в вашем городе",
    "rest": "🆕 Новая смена в вашем городе",
    "replacement": "🛟 Нужна замена — запись открыта прямо сейчас",
}


async def broadcast_new_shift(bot: Bot, services: Services, shift: Shift, wave: str = "first") -> int:
    """Рассылка новой смены волнами (TeamService.recipients): своя команда и «Надёжные» — первыми."""
    employer = await services.users.get(shift.employer_id)
    header = HEADERS[wave]
    if shift.audience == "team":
        header = f"👥 Смена для своей команды «{employer.display_name if employer else 'компании'}»"
    elif wave == "first" and services.team.early_until(shift) is not None:
        header = f"⭐ Ранний доступ: смена видна вам на {services.settings.early_access_min} мин раньше остальных"
    if shift.urgent and wave != "replacement":
        header = "🔥 Срочно! " + header
    text = header + "\n\n" + shift_card(shift, employer=employer)
    sent = 0
    for worker_id in await services.team.recipients(shift, wave):
        if await safe_send(bot, worker_id, text, reply_markup=kb.shift_details_kb(shift.id)):
            sent += 1
        await asyncio.sleep(BROADCAST_DELAY_S)
    log.info("shift %s broadcast (%s) to %s workers", shift.id, wave, sent)
    return sent


async def guarantee_replacement(bot: Bot, services: Services, shift: Shift) -> int:
    """Гарантия выхода: поздняя отмена или невыход — сразу ищем замену."""
    from ...services.bookings import booking_open

    shift = await services.shifts.require(shift.id)
    if not shift.guarantee or shift.status != "open" or not booking_open(shift, services.clock.now()):
        return 0
    if shift.free_slots <= 0:
        return 0
    await safe_send(bot, shift.employer_id,
                    f"🛟 Гарантия выхода: ищем замену на смену «{h(shift.title)}» {shift.starts_at:%d.%m %H:%M}. "
                    "Как только кто-то запишется — пришлём уведомление.")
    return await broadcast_new_shift(bot, services, shift, "replacement")
