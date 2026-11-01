"""Тестовый стенд: прогоняет настоящие апдейты через Dispatcher без сети."""
from __future__ import annotations

import itertools
from datetime import datetime
from typing import Any, AsyncGenerator, get_args

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import TelegramMethod
from aiogram.types import (
    CallbackQuery, Chat, Contact, InlineKeyboardMarkup, Location, Message, MessageOriginUser, Update, User,
)

from smena_bot.bot.app import build_bot, build_dispatcher


class MockedSession(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.requests: list[TelegramMethod] = []
        self._ids = itertools.count(10_000)

    async def make_request(self, bot: Bot, method: TelegramMethod, timeout: int | None = None) -> Any:
        self.requests.append(method)
        returning = method.__returning__
        if returning is Message or Message in get_args(returning):
            return Message(
                message_id=next(self._ids), date=datetime.now(),
                chat=Chat(id=getattr(method, "chat_id", None) or 1, type="private"),
                text=getattr(method, "text", None),
            )
        return True

    async def close(self) -> None:  # pragma: no cover
        pass

    async def stream_content(self, *args, **kwargs) -> AsyncGenerator[bytes, None]:  # pragma: no cover
        yield b""


class Harness:
    def __init__(self, services) -> None:
        self.services = services
        self.session = MockedSession()
        self.bot = build_bot("42:TEST", session=self.session)
        self.dp = build_dispatcher(services, throttle_limit=10_000)
        self._update_ids = itertools.count(1)
        self._msg_ids = itertools.count(1)

    # --- отправка апдейтов -------------------------------------------------
    def _user(self, user_id: int) -> User:
        return User(id=user_id, is_bot=False, first_name=f"U{user_id}")

    def _message(self, user_id: int, **kwargs) -> Message:
        return Message(
            message_id=next(self._msg_ids), date=datetime.now(),
            chat=Chat(id=user_id, type="private"), from_user=self._user(user_id), **kwargs,
        )

    async def _feed(self, **kwargs) -> None:
        await self.dp.feed_update(self.bot, Update(update_id=next(self._update_ids), **kwargs))

    async def send(self, user_id: int, text: str) -> None:
        await self._feed(message=self._message(user_id, text=text))

    async def send_contact(self, user_id: int, phone: str, owner_id: int | None = None) -> None:
        contact = Contact(phone_number=phone, first_name="X", user_id=owner_id if owner_id is not None else user_id)
        await self._feed(message=self._message(user_id, contact=contact))

    async def send_location(self, user_id: int, lat: float, lon: float, forwarded_from: int | None = None) -> None:
        extra = {}
        if forwarded_from is not None:
            extra["forward_origin"] = MessageOriginUser(
                type="user", date=datetime.now(), sender_user=self._user(forwarded_from))
        await self._feed(message=self._message(user_id, location=Location(latitude=lat, longitude=lon), **extra))

    async def press(self, user_id: int, data: str) -> None:
        call = CallbackQuery(
            id=str(next(self._update_ids)), from_user=self._user(user_id), chat_instance="ci",
            data=data, message=self._message(user_id, text="..."),
        )
        await self._feed(callback_query=call)

    async def click(self, user_id: int, button_text: str) -> None:
        """Нажимает inline-кнопку из последнего сообщения с клавиатурой, отправленного пользователю."""
        await self.press(user_id, self.button_data(user_id, button_text))

    # --- проверки ----------------------------------------------------------
    def sent_to(self, user_id: int) -> list[TelegramMethod]:
        return [r for r in self.session.requests if getattr(r, "chat_id", None) == user_id]

    def texts_to(self, user_id: int) -> list[str]:
        return [r.text for r in self.sent_to(user_id) if getattr(r, "text", None)]

    def last_text(self, user_id: int) -> str:
        texts = self.texts_to(user_id)
        return texts[-1] if texts else ""

    def alerts(self) -> list[str]:
        return [r.text for r in self.session.requests if type(r).__name__ == "AnswerCallbackQuery" and r.text]

    def button_data(self, user_id: int, button_text: str) -> str:
        # Ищем в обратном порядке: сообщения, правки текста и правки клавиатуры.
        for req in reversed(self.session.requests):
            markup = getattr(req, "reply_markup", None)
            if not isinstance(markup, InlineKeyboardMarkup):
                continue
            if getattr(req, "chat_id", None) not in (user_id, None):
                continue
            for row in markup.inline_keyboard:
                for button in row:
                    if button_text in button.text:
                        return button.callback_data
        raise AssertionError(f"Кнопка «{button_text}» не найдена для {user_id}")
