"""Ограничение частоты запросов: фиксированное окно на ключ (сессия или IP)."""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class Decision:
    allowed: bool
    limit: int
    remaining: int
    reset_s: int


class RateLimiter:
    MAX_KEYS = 100_000  # предохранитель от роста памяти при атаке с множества адресов

    def __init__(self, limit: int, window_s: float = 60.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.limit = limit
        self.window_s = window_s
        self.clock = clock
        self._windows: dict[str, tuple[float, int]] = {}

    def hit(self, key: str) -> Decision:
        now = self.clock()
        started, count = self._windows.get(key, (now, 0))
        if now - started >= self.window_s:
            started, count = now, 0
        if len(self._windows) >= self.MAX_KEYS and key not in self._windows:
            self._prune(now)
        count += 1
        self._windows[key] = (started, count)
        reset_s = max(math.ceil(started + self.window_s - now), 1)
        return Decision(count <= self.limit, self.limit, max(self.limit - count, 0), reset_s)

    def _prune(self, now: float) -> None:
        expired = [k for k, (started, _) in self._windows.items() if now - started >= self.window_s]
        for key in expired:
            del self._windows[key]
        if len(self._windows) >= self.MAX_KEYS:
            self._windows.clear()
