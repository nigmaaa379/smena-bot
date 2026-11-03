"""Вход и выход: Telegram, код из письма или SMS, Яндекс ID, VK ID, Apple; обновление токенов.

Привязка дополнительных способов входа к аккаунту — в identities.py, но подтверждение входов
Telegram/Яндекс/VK у них общее: POST /api/v1/auth/logins/{id}/session."""
from __future__ import annotations

import logging
import re
from urllib.parse import urlencode

from aiohttp import web

from ...services.apple import AppleTokenInvalid
from ...services.auth import LoginPending, SessionToken
from ...services.oauth import OAuthFailed
from ...services.otp import CODE_LENGTH, OtpThrottled
from ..context import ApiContext, ctx
from ..guards import principal
from ..middlewares import client_ip
from ..parsing import Fields, read_json
from ..responses import ApiError, created, no_content, not_found, ok, unauthorized
from ..serializers import identity_json, iso

log = logging.getLogger(__name__)
routes = web.RouteTableDef()

LOGIN_ID = re.compile(r"^[A-Za-z0-9_-]{20,40}$")
OTP_ID = re.compile(r"^[A-Za-z0-9_-]{20,40}$")
LOGIN_PREFIX = "login_"
OAUTH_PROVIDERS = ("yandex", "vk")


def limit_login(request: web.Request, scope: str = "login") -> None:
    decision = ctx(request).login_limiter.hit(f"{scope}:{client_ip(request)}")
    if not decision.allowed:
        raise ApiError(429, "rate_limited", "Слишком много попыток входа. Подождите минуту.",
                       headers={"Retry-After": str(decision.reset_s)})


def session_json(session: SessionToken, c: ApiContext) -> dict:
    return {
        "access_token": session.token,
        "token_type": "Bearer",
        "expires_at": iso(session.expires_at, c.tz),
        "refresh_token": session.refresh_token,
        "refresh_expires_at": iso(session.refresh_expires_at, c.tz),
        "user_id": session.user_id,
        "method": session.method,
    }


def linked_json(identity, c: ApiContext) -> dict:
    return {"status": "linked", "identity": identity_json(identity, c.tz)}


def unavailable() -> ApiError:
    return ApiError(503, "method_unavailable", "Этот способ входа сейчас недоступен.")


# --- Telegram ------------------------------------------------------------------------------

async def start_telegram(request: web.Request, link_user_id: int | None = None) -> web.Response:
    c = ctx(request)
    limit_login(request)
    if not c.bot_username:
        raise ApiError(503, "login_unavailable", "Вход временно недоступен.")
    login = await c.services.auth.start_login("telegram", link_user_id=link_user_id)
    start = LOGIN_PREFIX + login.id
    return created({
        "id": login.id,
        "secret": login.secret,
        "expires_at": iso(login.expires_at, c.tz),
        "deep_link": f"https://t.me/{c.bot_username}?start={start}",
        "app_link": f"tg://resolve?domain={c.bot_username}&start={start}",
    })


@routes.post("/api/v1/auth/logins")
async def start_login(request: web.Request) -> web.Response:
    return await start_telegram(request)


@routes.post("/api/v1/auth/logins/{login_id}/session")
async def exchange_login(request: web.Request) -> web.Response:
    login_id = request.match_info["login_id"]
    if not LOGIN_ID.match(login_id):
        raise not_found("Вход не найден. Начните заново.")
    fields = Fields(await read_json(request))
    secret = fields.string("secret", max_len=128)
    completion = fields.string("code", required=False, max_len=128)
    fields.check()
    c = ctx(request)
    try:
        result = await c.services.auth.exchange(login_id, secret, completion)
    except LoginPending as pending:
        return ok({"status": "pending", "message": pending.message}, status=202)
    if result.linked is not None:
        return ok(linked_json(result.linked, c))
    return created(session_json(result.session, c))


# --- Яндекс ID и VK ID ---------------------------------------------------------------------

def redirect_uri(c: ApiContext, provider: str) -> str:
    return f"{c.services.settings.public_url.rstrip('/')}/api/v1/auth/oauth/{provider}/callback"


async def start_oauth(request: web.Request, provider: str, link_user_id: int | None = None) -> web.Response:
    c = ctx(request)
    limit_login(request)
    oauth = c.services.oauth.get(provider)
    if oauth is None:
        raise unavailable()
    login = await c.services.auth.start_login(provider, link_user_id=link_user_id)
    from ...services.oauth import code_challenge

    url = oauth.authorize_url(state=login.id, code_challenge=code_challenge(login.pkce_verifier),
                              redirect_uri=redirect_uri(c, provider))
    return created({"id": login.id, "secret": login.secret, "expires_at": iso(login.expires_at, c.tz),
                    "authorize_url": url, "callback_scheme": c.services.settings.app_redirect_url.split(":")[0]})


def provider_of(request: web.Request) -> str:
    provider = request.match_info["provider"]
    if provider not in OAUTH_PROVIDERS:
        raise not_found()
    return provider


@routes.post("/api/v1/auth/oauth/{provider}")
async def oauth_login(request: web.Request) -> web.Response:
    return await start_oauth(request, provider_of(request))


@routes.get("/api/v1/auth/oauth/{provider}/callback")
async def oauth_callback(request: web.Request) -> web.Response:
    """Провайдер вернул пользователя. Отвечаем переходом в приложение — с кодом завершения или ошибкой."""
    c = ctx(request)
    provider = provider_of(request)
    state = request.query.get("state", "")
    if not LOGIN_ID.match(state):
        return _to_app(c, {"error": "expired"})
    verifier = await c.services.auth.pending_oauth(state, provider)
    if verifier is None:
        return _to_app(c, {"login": state, "error": "expired"})
    code = request.query.get("code", "")
    if request.query.get("error") or not code or len(code) > 2048:
        await c.services.auth.fail_oauth(state, provider)
        return _to_app(c, {"login": state, "error": "cancelled"})
    params = {k: v[:256] for k, v in request.query.items() if k in ("device_id", "state")}
    try:
        found = await c.services.oauth[provider].fetch_profile(
            code=code, code_verifier=verifier, redirect_uri=redirect_uri(c, provider), params=params)
    except OAuthFailed:
        await c.services.auth.fail_oauth(state, provider)
        return _to_app(c, {"login": state, "error": "failed"})
    completion = await c.services.auth.complete_oauth(state, provider, found.subject, found.display, found.profile)
    if completion is None:
        return _to_app(c, {"login": state, "error": "expired"})
    return _to_app(c, {"login": state, "code": completion})


def _to_app(c: ApiContext, query: dict[str, str]) -> web.Response:
    target = c.services.settings.app_redirect_url + "?" + urlencode(query)
    return web.Response(status=302, headers={"Location": target})


# --- код из письма или SMS -----------------------------------------------------------------

async def start_otp(request: web.Request, link_user_id: int | None = None) -> web.Response:
    c = ctx(request)
    limit_login(request, "otp")
    fields = Fields(await read_json(request))
    channel = fields.string("channel", max_len=10)
    if channel and channel not in ("email", "phone"):
        fields.fail("channel", "email или phone.")
    destination = fields.string("destination", max_len=254)
    if channel in ("email", "phone"):
        from ...services.otp import normalize_destination

        fields.validate("destination", destination, lambda v: normalize_destination(channel, v))
    fields.check()
    if not c.services.otp.available(channel):
        raise unavailable()
    try:
        challenge = await c.services.otp.start(channel, destination, link_user_id=link_user_id)
    except OtpThrottled as throttled:
        raise ApiError(429, throttled.code, throttled.message,
                       headers={"Retry-After": str(throttled.retry_after_s)}) from None
    return created({
        "id": challenge.id,
        "channel": challenge.channel,
        "masked_destination": challenge.masked,
        "expires_at": iso(challenge.expires_at, c.tz),
        "resend_after_s": challenge.resend_after_s,
        "code_length": CODE_LENGTH,
    })


async def read_code(request: web.Request) -> tuple[str, str]:
    challenge_id = request.match_info["challenge_id"]
    if not OTP_ID.match(challenge_id):
        raise not_found("Код не найден. Запросите новый.")
    limit_login(request, "otp-verify")
    fields = Fields(await read_json(request))
    code = fields.string("code", max_len=12)
    fields.check()
    return challenge_id, code


@routes.post("/api/v1/auth/otp")
async def otp_login(request: web.Request) -> web.Response:
    return await start_otp(request)


@routes.post("/api/v1/auth/otp/{challenge_id}/session")
async def otp_session(request: web.Request) -> web.Response:
    c = ctx(request)
    challenge_id, code = await read_code(request)
    result = await c.services.otp.verify(challenge_id, code)
    if result.link_user_id is not None:
        raise not_found("Код не найден. Запросите новый.")  # код привязки не годится для входа
    user_id = await c.services.accounts.sign_in(result.channel, result.destination, display=result.destination)
    return created(session_json(await c.services.auth.create_session(user_id, result.channel), c))


# --- Sign in with Apple --------------------------------------------------------------------

async def verify_apple(request: web.Request):
    c = ctx(request)
    limit_login(request)
    if not c.services.apple.enabled:
        raise unavailable()
    fields = Fields(await read_json(request))
    token = fields.string("identity_token", max_len=8192)
    nonce = fields.string("nonce", max_len=128)
    full_name = fields.string("full_name", required=False, max_len=100)
    fields.check()
    try:
        identity = await c.services.apple.verify(token, nonce)
    except AppleTokenInvalid as err:
        raise ApiError(401, err.code, err.message) from None
    # Имя Apple отдаёт только при первом входе — сохраняем для анкеты.
    profile = {"full_name": full_name, "email": "" if identity.private_email else identity.email}
    display = identity.email or full_name or "Apple ID"
    return identity, display, profile


@routes.post("/api/v1/auth/apple")
async def apple_login(request: web.Request) -> web.Response:
    c = ctx(request)
    identity, display, profile = await verify_apple(request)
    user_id = await c.services.accounts.sign_in("apple", identity.subject, display=display, profile=profile)
    return created(session_json(await c.services.auth.create_session(user_id, "apple"), c))


# --- токены --------------------------------------------------------------------------------

@routes.post("/api/v1/auth/refresh")
async def refresh(request: web.Request) -> web.Response:
    c = ctx(request)
    fields = Fields(await read_json(request))
    token = fields.string("refresh_token", max_len=128)
    fields.check()
    session = await c.services.auth.refresh(token)
    if session is None:
        limit_login(request, "refresh")  # перебор refresh-токенов упирается в лимит входов
        raise unauthorized("Сессия истекла. Войдите заново.")
    return ok(session_json(session, c))


@routes.delete("/api/v1/auth/session")
async def logout(request: web.Request) -> web.Response:
    services = ctx(request).services
    session_id = principal(request).session_id
    await services.auth.revoke(session_id)
    await services.push.forget_session(session_id)   # пуши этого аккаунта на устройство больше не идут
    return no_content()
