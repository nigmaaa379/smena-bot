"""Промежуточные обработчики: ошибки, заголовки безопасности, лимиты частоты."""
from __future__ import annotations

import logging

from aiohttp import web

from ..services.documents import SIGN_CONTEXT, SignContext
from ..services.errors import DomainError
from .context import PRINCIPAL, ctx
from .responses import ApiError, error_response, unauthorized

log = logging.getLogger(__name__)

DOMAIN_STATUS = {"not_found": 404, "forbidden": 403, "conflict": 409, "rule_violation": 422,
                 "login_denied": 403, "login_expired": 410, "payment_unavailable": 502,
                 "otp_invalid": 422, "otp_expired": 410, "method_unavailable": 503, "delivery_failed": 502,
                 "oauth_failed": 502, "apple_token_invalid": 401,
                 "lookup_unavailable": 503, "tax_status_required": 403,
                 "offer_required": 409}
HTTP_CODES = {400: "bad_request", 404: "not_found", 405: "method_not_allowed", 413: "payload_too_large",
              415: "unsupported_media_type"}
OPTIONAL_AUTH_PATHS = frozenset({"/api/v1/crashes"})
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


@web.middleware
async def auth_middleware(request: web.Request, handler):
    """Bearer-токен сессии. Без заголовка — анонимный запрос; с неверным токеном — 401."""
    header = request.headers.get("Authorization")
    if header is not None:
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise unauthorized()
        found = await ctx(request).services.auth.resolve(token.strip())
        if found is None and request.path in OPTIONAL_AUTH_PATHS:
            return await handler(request)   # отчёт о падении примем и с истёкшей сессией — анонимно
        if found is None:
            # Перебор токенов упирается в лимит по IP, как и анонимные запросы.
            if not ctx(request).limiter.hit(f"ip:{client_ip(request)}").allowed:
                raise ApiError(429, "rate_limited", "Слишком много запросов. Подождите немного.")
            raise unauthorized("Сессия истекла. Войдите заново.")
        request[PRINCIPAL] = found
        # Контекст для простой электронной подписи: канал, сессия, способ входа, IP, клиент.
        SIGN_CONTEXT.set(SignContext(channel="app", session_id=found.session_id, auth_method=found.method,
                                     ip=client_ip(request),
                                     user_agent=request.headers.get("User-Agent", "")[:200]))
    return await handler(request)


def client_ip(request: web.Request) -> str:
    if ctx(request).services.settings.api_trust_proxy:
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            # Правый адрес добавил наш прокси — его клиент не может подделать.
            return forwarded.split(",")[-1].strip()
    return request.remote or "unknown"


def rate_limit_key(request: web.Request) -> str:
    principal = request.get(PRINCIPAL)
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
    # Страница виджета карты задаёт собственную, более узкую под виджет CSP — её не перетираем.
    own_csp = response.headers.get("Content-Security-Policy")
    response.headers.update(SECURITY_HEADERS)
    if own_csp:
        response.headers["Content-Security-Policy"] = own_csp
    response.headers["Server"] = "smena"
