"""Оценки 1–5 после подтверждённой смены: исполнитель ↔ работодатель."""
from __future__ import annotations

import logging

from aiogram import Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters.callback_data import CallbackData
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from ...services.container import Services
from ...services.errors import DomainError

log = logging.getLogger(__name__)


class RateCb(CallbackData, prefix="rt"):
    id: int
    score: int


def rating_kb(booking_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=f"{score}⭐", callback_data=RateCb(id=booking_id, score=score).pack())
        for score in range(1, 6)
    ]])


async def rate(call: CallbackQuery, callback_data: RateCb, services: Services) -> None:
    try:
        result = await services.ratings.rate(call.from_user.id, callback_data.id, callback_data.score)
    except DomainError as err:
        await call.answer(err.message, show_alert=True)
        return
    log.info("rating booking=%s from=%s score=%s", result.booking_id, result.from_id, result.score)
    await call.answer(f"Спасибо! Ваша оценка: {'⭐' * result.score}")
    try:
        await call.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:  # сообщение устарело — не критично
        pass


def create_router() -> Router:
    router = Router(name="ratings")
    router.callback_query.register(rate, RateCb.filter())
    return router
