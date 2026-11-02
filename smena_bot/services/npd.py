"""Проверка статуса плательщика налога на профессиональный доход (самозанятого) в ФНС.

Публичный сервис ФНС: POST {inn, requestDate} → {status: bool, message}. Сервис ограничивает
частоту запросов с одного IP, поэтому запросы идут через общий лимит; что не влезло —
досчитывает фоновая задача планировщика."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import date
from typing import Callable, Protocol

import aiohttp

from ..config import Settings

log = logging.getLogger(__name__)

TIMEOUT_S = 10
MY_TAX_URL = "https://npd.nalog.ru/app/"


class NpdBusy(Exception):
    """Лимит запросов исчерпан — проверим позже."""


class NpdFailed(Exception):
    """ФНС не ответила или ответила ошибкой — проверим позже."""


@dataclass(frozen=True)
class NpdResult:
    registered: bool
    message: str = ""


class NpdChecker(Protocol):
    name: str

    async def status(self, inn: str, on: date) -> NpdResult: ...


class SlidingLimit:
    """Не больше `limit` запросов за `window_s` секунд (без ожидания: занято — NpdBusy)."""

    def __init__(self, limit: int, window_s: float = 60.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.limit = max(limit, 1)
        self.window_s = window_s
        self.clock = clock
        self._hits: deque[float] = deque()

    def try_acquire(self) -> bool:
        now = self.clock()
        while self._hits and now - self._hits[0] >= self.window_s:
            self._hits.popleft()
        if len(self._hits) >= self.limit:
            return False
        self._hits.append(now)
        return True


class FnsNpdChecker:
    name = "fns"

    def __init__(self, url: str, rate_per_min: int) -> None:
        self.url = url
        self.limit = SlidingLimit(rate_per_min)

    async def status(self, inn: str, on: date) -> NpdResult:
        if not self.limit.try_acquire():
            raise NpdBusy()
        body = {"inn": inn, "requestDate": on.isoformat()}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_S)) as http:
                async with http.post(self.url, json=body, headers={"Accept": "application/json"}) as resp:
                    status = resp.status
                    payload = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
            log.warning("npd check failed: %s", type(err).__name__)
            raise NpdFailed() from None
        if not isinstance(payload, dict):
            raise NpdFailed()
        if status == 200 and isinstance(payload.get("status"), bool):
            return NpdResult(payload["status"], str(payload.get("message") or "")[:300])
        code = str(payload.get("code") or "")
        log.warning("npd check rejected: %s %s", status, code)
        if "limited" in code or status == 429:
            raise NpdBusy()
        raise NpdFailed()


@dataclass
class FakeNpdChecker:
    """Для разработки и тестов: все ИНН — самозанятые, кроме перечисленных в `unregistered`."""

    name: str = "fake"
    unregistered: set[str] = field(default_factory=set)
    failing: bool = False
    busy: bool = False
    calls: list[str] = field(default_factory=list)

    async def status(self, inn: str, on: date) -> NpdResult:
        self.calls.append(inn)
        if self.busy:
            raise NpdBusy()
        if self.failing:
            raise NpdFailed()
        if inn in self.unregistered:
            return NpdResult(False, f"{inn} не является плательщиком налога на профессиональный доход")
        return NpdResult(True, f"{inn} является плательщиком налога на профессиональный доход")


def build_npd_checker(settings: Settings) -> NpdChecker:
    if settings.npd_check == "fake":
        return FakeNpdChecker()
    return FnsNpdChecker(settings.npd_api_url, settings.npd_rate_per_min)
