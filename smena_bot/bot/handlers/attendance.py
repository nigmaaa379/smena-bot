"""Отметки на смене (реализуется в следующей фиче)."""
from __future__ import annotations

from aiogram.types import InlineKeyboardButton


def attendance_buttons(booking_id: int, status: str) -> list[list[InlineKeyboardButton]]:
    return []


def employer_attendance_buttons(shift, roster) -> list[list[InlineKeyboardButton]]:
    return []
