"""Защита от флуда: ограничение частоты апдейтов от одного пользователя."""
from __future__ import annotations

import logging
import time
from collections import deque
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

log = logging.getLogger(__name__)


class ThrottlingMiddleware(BaseMiddleware):
    """Скользящее окно: не больше `limit` событий за `window_s` секунд на пользователя.

    Лишние апдейты отбрасываются (один раз за окно пользователь получает предупреждение).
    Администраторы не ограничиваются."""

    MAX_TRACKED = 50_000  # предохранитель от роста памяти

    def __init__(self, limit: int = 20, window_s: float = 10.0, exempt: frozenset[int] = frozenset(),
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.limit = limit
        self.window_s = window_s
        self.exempt = exempt
        self.clock = clock
        self._hits: dict[int, deque[float]] = {}
        self._warned: dict[int, float] = {}

    def _allowed(self, user_id: int) -> bool:
        now = self.clock()
        if len(self._hits) > self.MAX_TRACKED:
            self._gc(now)
        hits = self._hits.setdefault(user_id, deque())
        while hits and now - hits[0] > self.window_s:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True

    def _gc(self, now: float) -> None:
        stale = [uid for uid, hits in self._hits.items() if not hits or now - hits[-1] > self.window_s]
        for uid in stale:
            self._hits.pop(uid, None)
            self._warned.pop(uid, None)

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        user = getattr(event, "from_user", None)
        if user is None or user.id in self.exempt or self._allowed(user.id):
            return await handler(event, data)
        now = self.clock()
        if now - self._warned.get(user.id, -self.window_s - 1) > self.window_s:
            self._warned[user.id] = now
            log.warning("throttled user=%s", user.id)
            text = "Слишком много запросов. Подождите несколько секунд."
            if isinstance(event, CallbackQuery):
                await event.answer(text, show_alert=False)
            elif isinstance(event, Message):
                await event.answer(text)
        elif isinstance(event, CallbackQuery):
            await event.answer()
        return None
