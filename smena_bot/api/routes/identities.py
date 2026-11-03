"""Способы входа аккаунта: список, привязка новых, отвязка."""
from __future__ import annotations

from aiohttp import web

from ..context import ctx
from ..guards import principal
from ..parsing import path_id
from ..responses import no_content, not_found, ok
from ..serializers import identity_json
from .auth import OAUTH_PROVIDERS, linked_json, read_code, start_oauth, start_otp, start_telegram, verify_apple

routes = web.RouteTableDef()


@routes.get("/api/v1/me/identities")
async def list_identities(request: web.Request) -> web.Response:
    c = ctx(request)
    identities = await c.services.accounts.for_user(principal(request).user_id)
    return ok([identity_json(i, c.tz) for i in identities])


@routes.delete("/api/v1/me/identities/{id}")
async def unlink(request: web.Request) -> web.Response:
    await ctx(request).services.accounts.unlink(principal(request).user_id, path_id(request))
    return no_content()


@routes.post("/api/v1/me/identities/telegram")
async def link_telegram(request: web.Request) -> web.Response:
    return await start_telegram(request, link_user_id=principal(request).user_id)


@routes.post("/api/v1/me/identities/oauth/{provider}")
async def link_oauth(request: web.Request) -> web.Response:
    provider = request.match_info["provider"]
    if provider not in OAUTH_PROVIDERS:
        raise not_found()
    return await start_oauth(request, provider, link_user_id=principal(request).user_id)


@routes.post("/api/v1/me/identities/otp")
async def link_otp(request: web.Request) -> web.Response:
    return await start_otp(request, link_user_id=principal(request).user_id)


@routes.post("/api/v1/me/identities/otp/{challenge_id}")
async def confirm_otp(request: web.Request) -> web.Response:
    c = ctx(request)
    user_id = principal(request).user_id
    challenge_id, code = await read_code(request)
    result = await c.services.otp.verify(challenge_id, code)
    if result.link_user_id != user_id:
        raise not_found("Код не найден. Запросите новый.")
    identity = await c.services.accounts.link(user_id, result.channel, result.destination,
                                              display=result.destination)
    return ok(linked_json(identity, c))


@routes.post("/api/v1/me/identities/apple")
async def link_apple(request: web.Request) -> web.Response:
    c = ctx(request)
    user_id = principal(request).user_id
    identity, display, profile = await verify_apple(request)
    linked = await c.services.accounts.link(user_id, "apple", identity.subject, display=display, profile=profile)
    return ok(linked_json(linked, c))
