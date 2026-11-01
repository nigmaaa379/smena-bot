"""Промежуточные обработчики: ошибки, заголовки безопасности, лимиты частоты."""
from __future__ import annotations

import logging

from aiohttp import web

from ..services.errors import DomainError
from .context import ctx
from .responses import ApiError, error_response

log = logging.getLogger(__name__)

DOMAIN_STATUS = {"not_found": 404, "forbidden": 403, "conflict": 409, "rule_violation": 422}
HTTP_CODES = {400: "bad_request", 404: "not_found", 405: "method_not_allowed", 413: "payload_too_large",
              415: "unsupported_media_type"}
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
}


@web.middleware
async def errors_middleware(request: web.Request, handler):
    try:
        return await handler(request)
    except ApiError as err:
        return err.response()
    except DomainError as err:
        return error_response(DOMAIN_STATUS.get(err.code, 422), err.code, err.message)
    except web.HTTPException as exc:
        if exc.status < 400:
            raise
        code = HTTP_CODES.get(exc.status, "http_error")
        return error_response(exc.status, code, "Запрос не может быть обработан.", headers=_allow(exc))
    except Exception:
        # Детали — только в лог сервера; клиенту — нейтральный текст без стека и SQL.
        log.exception("unhandled API error: %s %s", request.method, request.path)
        return error_response(500, "internal_error", "Что-то пошло не так. Попробуйте ещё раз.")


def _allow(exc: web.HTTPException) -> dict[str, str] | None:
    allow = exc.headers.get("Allow")
    return {"Allow": allow} if allow else None


def client_ip(request: web.Request) -> str:
    if ctx(request).services.settings.api_trust_proxy:
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            # Правый адрес добавил наш прокси — его клиент не может подделать.
            return forwarded.split(",")[-1].strip()
    return request.remote or "unknown"


def rate_limit_key(request: web.Request) -> str:
    principal = request.get("principal")
    return f"session:{principal.session_id}" if principal else f"ip:{client_ip(request)}"


@web.middleware
async def rate_limit_middleware(request: web.Request, handler):
    decision = ctx(request).limiter.hit(rate_limit_key(request))
    headers = {
        "X-RateLimit-Limit": str(decision.limit),
        "X-RateLimit-Remaining": str(decision.remaining),
        "X-RateLimit-Reset": str(decision.reset_s),
    }
    if not decision.allowed:
        raise ApiError(429, "rate_limited", "Слишком много запросов. Подождите немного.",
                       headers={**headers, "Retry-After": str(decision.reset_s)})
    response = await handler(request)
    response.headers.update(headers)
    return response


async def on_prepare(request: web.Request, response: web.StreamResponse) -> None:
    response.headers.update(SECURITY_HEADERS)
    response.headers["Server"] = "smena"
