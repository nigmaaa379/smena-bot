"""Разбор и проверка входных данных запроса. Всё, что пришло от клиента, — недоверенное."""
from __future__ import annotations

import json
import math
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from aiohttp import web

from ..services.errors import DomainError
from .responses import ApiError


async def read_json(request: web.Request) -> dict[str, Any]:
    """Тело запроса — JSON-объект. Пустое тело — пустой объект."""
    raw = await request.read()
    if not raw:
        return {}
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise ApiError(400, "invalid_json", "Тело запроса — некорректный JSON.") from None
    if not isinstance(body, dict):
        raise ApiError(400, "invalid_json", "Тело запроса должно быть JSON-объектом.")
    return body


class Fields:
    """Собирает ошибки по всем полям сразу, чтобы форма в приложении подсветила их вместе."""

    def __init__(self, body: dict[str, Any]) -> None:
        self.body = body
        self.errors: list[dict[str, str]] = []

    def _fail(self, field: str, message: str) -> None:
        self.errors.append({"field": field, "message": message})

    def has(self, name: str) -> bool:
        return name in self.body and self.body[name] is not None

    def string(self, name: str, *, required: bool = True, max_len: int = 1000, default: str = "") -> str:
        value = self.body.get(name)
        if value is None:
            if required:
                self._fail(name, "Обязательное поле.")
            return default
        if not isinstance(value, str):
            self._fail(name, "Ожидается строка.")
            return default
        value = value.strip()
        if required and not value:
            self._fail(name, "Обязательное поле.")
        elif len(value) > max_len:
            self._fail(name, f"Не длиннее {max_len} символов.")
        return value

    def integer(self, name: str, *, min_value: int, max_value: int, required: bool = True) -> int | None:
        value = self.body.get(name)
        if value is None:
            if required:
                self._fail(name, "Обязательное поле.")
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            self._fail(name, "Ожидается целое число.")
            return None
        if not min_value <= value <= max_value:
            self._fail(name, f"От {min_value} до {max_value}.")
            return None
        return value

    def number(self, name: str, *, min_value: float, max_value: float) -> float | None:
        value = self.body.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            self._fail(name, "Ожидается число.")
            return None
        if not min_value <= value <= max_value:
            self._fail(name, f"От {min_value} до {max_value}.")
            return None
        return float(value)

    def boolean(self, name: str, *, required: bool = True) -> bool | None:
        value = self.body.get(name)
        if value is None and not required:
            return None
        if not isinstance(value, bool):
            self._fail(name, "Ожидается true или false.")
            return None
        return value

    def datetime_local(self, name: str, tz: ZoneInfo) -> datetime | None:
        """ISO 8601. Время со смещением переводим в часовой пояс сервиса, без смещения — считаем местным."""
        raw = self.string(name, max_len=40)
        if not raw:
            return None
        try:
            value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            self._fail(name, "Дата и время в формате ISO 8601.")
            return None
        if value.tzinfo is not None:
            value = value.astimezone(tz).replace(tzinfo=None)
        return value.replace(second=0, microsecond=0)

    def validate(self, name: str, value: str, validator) -> None:
        """Проверка правилом бота (ИНН, телефон, ФИО…): ошибка привязывается к полю формы."""
        if not value or any(e["field"] == name for e in self.errors):
            return
        try:
            validator(value)
        except DomainError as err:
            self._fail(name, err.message)

    def fail(self, name: str, message: str) -> None:
        self._fail(name, message)

    def check(self) -> None:
        if self.errors:
            raise ApiError(422, "validation_failed", "Проверьте поля формы.", details=self.errors)


def query_int(request: web.Request, name: str, *, default: int, min_value: int, max_value: int) -> int:
    raw = request.query.get(name)
    if raw is None or raw == "":
        return default
    if not raw.isdigit() or not min_value <= int(raw) <= max_value:
        raise ApiError(400, "invalid_query", f"Параметр {name}: целое число от {min_value} до {max_value}.")
    return int(raw)


def query_bool(request: web.Request, name: str, *, default: bool = False) -> bool:
    raw = request.query.get(name)
    if raw is None or raw == "":
        return default
    if raw not in ("true", "false", "1", "0"):
        raise ApiError(400, "invalid_query", f"Параметр {name}: true или false.")
    return raw in ("true", "1")


def path_id(request: web.Request, name: str = "id") -> int:
    raw = request.match_info.get(name, "")
    if not raw.isdigit() or len(raw) > 18:
        raise ApiError(404, "not_found", "Не найдено.")
    return int(raw)
