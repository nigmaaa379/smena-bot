"""Вход через Telegram-бота и выход."""
from __future__ import annotations

import re

from aiohttp import web

from ...services.auth import LoginPending
from ..context import ctx
from ..guards import principal
from ..middlewares import client_ip
from ..parsing import Fields, read_json
from ..responses import ApiError, created, no_content, not_found, ok
from ..serializers import iso

routes = web.RouteTableDef()

LOGIN_ID = re.compile(r"^[A-Za-z0-9_-]{20,40}$")
LOGIN_PREFIX = "login_"


@routes.post("/api/v1/auth/logins")
async def start_login(request: web.Request) -> web.Response:
    c = ctx(request)
    decision = c.login_limiter.hit(f"login:{client_ip(request)}")
    if not decision.allowed:
        raise ApiError(429, "rate_limited", "Слишком много попыток входа. Подождите минуту.",
                       headers={"Retry-After": str(decision.reset_s)})
    if not c.bot_username:
        raise ApiError(503, "login_unavailable", "Вход временно недоступен.")
    login = await c.services.auth.start_login()
    start = LOGIN_PREFIX + login.id
    return created({
        "id": login.id,
        "secret": login.secret,
        "expires_at": iso(login.expires_at, c.tz),
        "deep_link": f"https://t.me/{c.bot_username}?start={start}",
        "app_link": f"tg://resolve?domain={c.bot_username}&start={start}",
    })


@routes.post("/api/v1/auth/logins/{login_id}/session")
async def exchange_login(request: web.Request) -> web.Response:
    login_id = request.match_info["login_id"]
    if not LOGIN_ID.match(login_id):
        raise not_found("Вход не найден. Начните заново.")
    fields = Fields(await read_json(request))
    secret = fields.string("secret", max_len=128)
    fields.check()
    c = ctx(request)
    try:
        session = await c.services.auth.exchange(login_id, secret)
    except LoginPending as pending:
        return ok({"status": "pending", "message": pending.message}, status=202)
    return created({
        "access_token": session.token,
        "token_type": "Bearer",
        "expires_at": iso(session.expires_at, c.tz),
        "telegram_id": session.telegram_id,
    })


@routes.delete("/api/v1/auth/session")
async def logout(request: web.Request) -> web.Response:
    await ctx(request).services.auth.revoke(principal(request).session_id)
    return no_content()
