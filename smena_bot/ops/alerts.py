"""Ошибки сервера → сообщение администраторам в Telegram.

Обработчик логов ловит записи уровня ERROR и выше (необработанные исключения бота, API,
планировщика, платёжного партнёра). Одинаковые ошибки не повторяются чаще раза в 10 минут,
всего — не больше 20 сообщений в час, чтобы при аварии не завалить чат.
"""
from __future__ import annotations

import asyncio
import html
import logging
import time
import traceback
from collections import deque
from typing import Awaitable, Callable

Send = Callable[[str], Awaitable[None]]

MAX_TEXT = 3500


class AlertHandler(logging.Handler):
    def __init__(self, send: Send, loop: asyncio.AbstractEventLoop, *, repeat_after_s: float = 600,
                 max_per_hour: int = 20, clock: Callable[[], float] = time.monotonic) -> None:
        super().__init__(level=logging.ERROR)
        self._send = send
        self._loop = loop
        self._repeat_after = repeat_after_s
        self._max_per_hour = max_per_hour
        self._clock = clock
        self._last_seen: dict[str, float] = {}
        self._sent: deque[float] = deque()
        self._tasks: set[asyncio.Task] = set()

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith(__name__):
            return
        try:
            if not self._allow(self._key(record)):
                return
            text = self.render(record)
            self._loop.call_soon_threadsafe(self._spawn, text)
        except Exception:  # обработчик логов не должен ронять приложение
            self.handleError(record)

    @staticmethod
    def _key(record: logging.LogRecord) -> str:
        exc = record.exc_info[0].__name__ if record.exc_info and record.exc_info[0] else ""
        return f"{record.name}|{record.msg}|{exc}"

    def _allow(self, key: str) -> bool:
        now = self._clock()
        last = self._last_seen.get(key)
        if last is not None and now - last < self._repeat_after:
            return False
        while self._sent and now - self._sent[0] > 3600:
            self._sent.popleft()
        if len(self._sent) >= self._max_per_hour:
            return False
        self._last_seen[key] = now
        self._sent.append(now)
        return True

    @staticmethod
    def render(record: logging.LogRecord) -> str:
        head = f"🚨 <b>{html.escape(record.levelname)}</b> {html.escape(record.name)}\n"
        body = html.escape(record.getMessage())
        if record.exc_info and record.exc_info[1] is not None:
            tb = "".join(traceback.format_exception(*record.exc_info)[-6:])
            body += f"\n<pre>{html.escape(tb[-2500:])}</pre>"
        text = head + body
        return text if len(text) <= MAX_TEXT else text[:MAX_TEXT - 1] + "…"

    def _spawn(self, text: str) -> None:
        task = self._loop.create_task(self._deliver(text))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _deliver(self, text: str) -> None:
        try:
            await self._send(text)
        except Exception as err:  # Telegram недоступен — только в лог, без рекурсии
            logging.getLogger(__name__).warning("alert not delivered: %s", err)

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)


def install(bot, admin_ids, loop: asyncio.AbstractEventLoop | None = None) -> AlertHandler | None:
    """Подключить оповещения к корневому логгеру. Без администраторов — ничего не делает."""
    admin_ids = list(admin_ids)
    if not admin_ids:
        return None

    async def send(text: str) -> None:
        for chat_id in admin_ids:
            try:
                await bot.send_message(chat_id, text, parse_mode="HTML", disable_web_page_preview=True)
            except Exception as err:
                logging.getLogger(__name__).warning("alert to %s failed: %s", chat_id, err)

    handler = AlertHandler(send, loop or asyncio.get_running_loop())
    logging.getLogger().addHandler(handler)
    return handler
