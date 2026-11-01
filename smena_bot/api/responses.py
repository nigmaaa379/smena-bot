"""Единый формат ответов API."""
from __future__ import annotations

import json
from typing import Any

from aiohttp import web


def dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def ok(data: Any, *, status: int = 200, meta: dict | None = None) -> web.Response:
    body: dict[str, Any] = {"data": data}
    if meta is not None:
        body["meta"] = meta
    return web.json_response(body, status=status, dumps=dumps)


def created(data: Any) -> web.Response:
    return ok(data, status=201)


def no_content() -> web.Response:
    return web.Response(status=204)


def error_response(status: int, code: str, message: str, details: list | None = None,
                   headers: dict[str, str] | None = None) -> web.Response:
    payload: dict[str, Any] = {"code": code, "message": message}
    if details:
        payload["details"] = details
    return web.json_response({"error": payload}, status=status, dumps=dumps, headers=headers)


class ApiError(Exception):
    """Ошибка уровня API: статус, машиночитаемый код и безопасный для показа текст."""

    def __init__(self, status: int, code: str, message: str, details: list | None = None,
                 headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details
        self.headers = headers

    def response(self) -> web.Response:
        return error_response(self.status, self.code, self.message, self.details, self.headers)


def unauthorized(message: str = "Войдите в приложение заново.") -> ApiError:
    return ApiError(401, "unauthorized", message, headers={"WWW-Authenticate": "Bearer"})


def forbidden(message: str = "Недостаточно прав.") -> ApiError:
    return ApiError(403, "forbidden", message)


def not_found(message: str = "Не найдено.") -> ApiError:
    return ApiError(404, "not_found", message)
