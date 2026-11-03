"""Зависимости API, общие для всех обработчиков."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Awaitable
from zoneinfo import ZoneInfo

from aiohttp import web

from ..services.auth import Principal
from ..services.container import Services
from .notifier import Notifier, NullNotifier
from .ratelimit import RateLimiter

log = logging.getLogger(__name__)


@dataclass
class ApiContext:
    services: Services
    notifier: Notifier = field(default_factory=NullNotifier)
    bot_username: str = ""
    limiter: RateLimiter | None = None
    login_limiter: RateLimiter | None = None
    lookup_limiter: RateLimiter | None = None   # автозаполнение по ИНН/БИК — платный справочник
    crash_limiter: RateLimiter | None = None    # отчёты о падениях принимаются и без входа
    _background: set[asyncio.Task] = field(default_factory=set)

    def __post_init__(self) -> None:
        settings = self.services.settings
        self.limiter = self.limiter or RateLimiter(settings.api_rate_limit)
        self.login_limiter = self.login_limiter or RateLimiter(settings.api_login_rate_limit)
        self.lookup_limiter = self.lookup_limiter or RateLimiter(settings.api_lookup_rate_limit)
        self.crash_limiter = self.crash_limiter or RateLimiter(settings.api_crash_rate_limit)
        self.tz = ZoneInfo(settings.timezone)

    def notify(self, coro: Awaitable[None]) -> None:
        """Уведомление уходит в фоне: ответ пользователю не ждёт Telegram, сбой не ломает действие."""
        task = asyncio.ensure_future(self._guard(coro))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    @staticmethod
    async def _guard(coro: Awaitable[None]) -> None:
        try:
            await coro
        except Exception:
            log.exception("notification failed")

    async def drain(self) -> None:
        while self._background:
            await asyncio.gather(*list(self._background), return_exceptions=True)


CTX = web.AppKey("ctx", ApiContext)
PRINCIPAL = web.RequestKey("principal", Principal)


def ctx(request: web.Request) -> ApiContext:
    return request.app[CTX]
