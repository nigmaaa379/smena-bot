from __future__ import annotations

from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from ..categories import CATEGORIES
from ..regions import REGIONS

# --- Тексты кнопок главного меню ---------------------------------------------
BTN_FIND = "🔍 Найти смену"
BTN_MY_SHIFTS = "📅 Мои смены"
BTN_EARNINGS = "💰 Заработок"
BTN_PROFILE = "👤 Профиль"
BTN_CREATE_SHIFT = "➕ Создать смену"
BTN_EMPLOYER_SHIFTS = "📋 Смены компании"
BTN_HELP = "❓ Помощь"
BTN_CANCEL = "✖️ Отмена"

REMOVE = ReplyKeyboardRemove()


class RoleCb(CallbackData, prefix="role"):
    role: str


class ConsentCb(CallbackData, prefix="consent"):
    ok: bool


class RegionCb(CallbackData, prefix="region"):
    scope: str  # reg — регистрация, srch — поиск, prof — смена города, shift — создание смены
    region: str


class CityCb(CallbackData, prefix="city"):
    scope: str
    city: str


def worker_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_FIND), KeyboardButton(text=BTN_MY_SHIFTS)],
            [KeyboardButton(text=BTN_EARNINGS), KeyboardButton(text=BTN_PROFILE)],
            [KeyboardButton(text=BTN_HELP)],
        ],
        resize_keyboard=True,
    )


def employer_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_CREATE_SHIFT), KeyboardButton(text=BTN_EMPLOYER_SHIFTS)],
            [KeyboardButton(text=BTN_PROFILE), KeyboardButton(text=BTN_HELP)],
        ],
        resize_keyboard=True,
    )


def cancel_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=BTN_CANCEL)]], resize_keyboard=True)


def contact_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📱 Отправить мой номер", request_contact=True)],
            [KeyboardButton(text=BTN_CANCEL)],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def location_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📍 Отправить геопозицию", request_location=True)],
            [KeyboardButton(text=BTN_CANCEL)],
        ],
        resize_keyboard=True,
    )


def role_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🙋 Ищу подработку", callback_data=RoleCb(role="worker").pack())],
        [InlineKeyboardButton(text="🏢 Я работодатель", callback_data=RoleCb(role="employer").pack())],
    ])


def consent_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Согласен", callback_data=ConsentCb(ok=True).pack()),
        InlineKeyboardButton(text="Отказаться", callback_data=ConsentCb(ok=False).pack()),
    ]])


def regions_kb(scope: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for region in REGIONS:
        builder.button(text=region, callback_data=RegionCb(scope=scope, region=region))
    builder.adjust(3)
    return builder.as_markup()


def cities_kb(scope: str, region: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for city in REGIONS[region]:
        builder.button(text=city, callback_data=CityCb(scope=scope, city=city))
    builder.adjust(2)
    builder.row(InlineKeyboardButton(text="← Регионы", callback_data=RegionCb(scope=scope, region="*").pack()))
    return builder.as_markup()


class CategoryCb(CallbackData, prefix="cat"):
    code: str


def categories_kb() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for code, title in CATEGORIES.items():
        builder.button(text=title, callback_data=CategoryCb(code=code))
    builder.adjust(1)
    return builder.as_markup()


# --- Поиск и записи -----------------------------------------------------------

class SearchCb(CallbackData, prefix="s"):
    city: str
    cat: str = "-"   # "-" — все категории
    page: int = 0


class SearchMenuCb(CallbackData, prefix="sm"):
    city: str
    what: str  # cat | city


class ShiftCb(CallbackData, prefix="sh"):
    id: int
    page: int = -1  # -1 — открыто не из списка (например, из рассылки)


class BookCb(CallbackData, prefix="bk"):
    shift_id: int


class CancelBookingCb(CallbackData, prefix="cb"):
    id: int
    confirm: bool = False


class EmpShiftCb(CallbackData, prefix="es"):
    id: int


class CancelShiftCb(CallbackData, prefix="cs"):
    id: int
    confirm: bool = False


def shift_details_kb(shift_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Подробнее и запись", callback_data=ShiftCb(id=shift_id).pack())
    ]])
