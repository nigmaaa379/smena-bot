"""Вход в приложение через Telegram-бота и сессии."""
from datetime import timedelta

import pytest

from smena_bot.api.app import create_app
from smena_bot.services.auth import LoginDenied, LoginExpired, digest
from smena_bot.services.errors import ConflictError, NotFoundError
from tests.api_client import ApiClient
from tests.conftest import NOW

USER = 4242


# --- сервис ------------------------------------------------------------------------------

async def test_login_approve_exchange_once(services):
    login = await services.auth.start_login()
    assert await services.auth.is_pending(login.id)
    assert await services.auth.approve(login.id, USER)
    session = (await services.auth.exchange(login.id, login.secret)).session
    assert session.user_id == USER
    assert (await services.auth.resolve(session.token)).user_id == USER
    with pytest.raises(ConflictError):
        await services.auth.exchange(login.id, login.secret)


async def test_wrong_secret_looks_like_unknown_login(services):
    login = await services.auth.start_login()
    await services.auth.approve(login.id, USER)
    with pytest.raises(NotFoundError):
        await services.auth.exchange(login.id, "guess")
    with pytest.raises(NotFoundError):
        await services.auth.exchange("x" * 24, login.secret)


async def test_denied_and_expired_logins(services, clock):
    denied = await services.auth.start_login()
    assert await services.auth.deny(denied.id, USER)
    assert not await services.auth.approve(denied.id, USER)  # решение принимается один раз
    with pytest.raises(LoginDenied):
        await services.auth.exchange(denied.id, denied.secret)
    late = await services.auth.start_login()
    clock.set(NOW + timedelta(seconds=services.settings.login_ttl_s + 1))
    assert not await services.auth.is_pending(late.id)
    assert not await services.auth.approve(late.id, USER)
    with pytest.raises(LoginExpired):
        await services.auth.exchange(late.id, late.secret)


async def test_secrets_are_stored_hashed(services):
    login = await services.auth.start_login()
    await services.auth.approve(login.id, USER)
    session = (await services.auth.exchange(login.id, login.secret)).session
    rows = [*await services.db.fetchall("SELECT * FROM app_logins"),
            *await services.db.fetchall("SELECT * FROM app_sessions")]
    dump = "\n".join(str(tuple(r)) for r in rows)
    assert login.secret not in dump and session.token not in dump and session.refresh_token not in dump
    assert digest(session.token) in dump and digest(session.refresh_token) in dump


async def test_session_expiry_and_revocation(services, clock):
    first = await services.auth.create_session(USER)
    second = await services.auth.create_session(USER)
    await services.auth.revoke((await services.auth.resolve(first.token)).session_id)
    assert await services.auth.resolve(first.token) is None
    assert await services.auth.resolve(second.token) is not None
    assert await services.auth.revoke_all(USER) == 1
    assert await services.auth.resolve(second.token) is None
    third = await services.auth.create_session(USER)
    clock.set(NOW + timedelta(days=services.settings.session_ttl_days, seconds=1))
    assert await services.auth.resolve(third.token) is None
    assert await services.auth.resolve("") is None and await services.auth.resolve("a" * 500) is None


# --- HTTP --------------------------------------------------------------------------------

async def test_login_flow_over_http(api):
    status, body, _ = await api.post("/api/v1/auth/logins")
    assert status == 201
    login = body["data"]
    assert login["deep_link"] == f"https://t.me/smena_test_bot?start=login_{login['id']}"
    assert login["app_link"].startswith("tg://resolve?domain=smena_test_bot&start=login_")
    assert login["expires_at"].endswith("+03:00")
    path = f"/api/v1/auth/logins/{login['id']}/session"
    status, body, _ = await api.post(path, {"secret": login["secret"]})
    assert status == 202 and body["data"]["status"] == "pending"
    await api.context.services.auth.approve(login["id"], USER)
    status, body, _ = await api.post(path, {"secret": login["secret"]})
    assert status == 201
    assert body["data"]["token_type"] == "Bearer" and body["data"]["user_id"] == USER
    assert body["data"]["refresh_token"] and body["data"]["method"] == "telegram"
    status, body, _ = await api.post(path, {"secret": login["secret"]})
    assert status == 409


async def test_denied_and_expired_over_http(api, clock):
    _, body, _ = await api.post("/api/v1/auth/logins")
    login = body["data"]
    await api.context.services.auth.deny(login["id"], USER)
    status, body, _ = await api.post(f"/api/v1/auth/logins/{login['id']}/session", {"secret": login["secret"]})
    assert status == 403 and body["error"]["code"] == "login_denied"
    _, body, _ = await api.post("/api/v1/auth/logins")
    late = body["data"]
    clock.set(NOW + timedelta(minutes=10))
    status, body, _ = await api.post(f"/api/v1/auth/logins/{late['id']}/session", {"secret": late["secret"]})
    assert status == 410 and body["error"]["code"] == "login_expired"


async def test_exchange_validates_input(api):
    status, body, _ = await api.post("/api/v1/auth/logins/short/session", {"secret": "x"})
    assert status == 404
    status, body, _ = await api.post("/api/v1/auth/logins/" + "a" * 24 + "/session", {})
    assert status == 422 and body["error"]["details"][0]["field"] == "secret"
    status, body, _ = await api.request("POST", "/api/v1/auth/logins/" + "a" * 24 + "/session", data=b"{oops")
    assert status == 400 and body["error"]["code"] == "invalid_json"
    status, _, _ = await api.request("POST", "/api/v1/auth/logins/" + "a" * 24 + "/session",
                                     data=b"{" + b" " * 70_000 + b"}")
    assert status == 413


async def test_logout_revokes_token(api):
    token = await api.login(USER)
    status, _, _ = await api.delete("/api/v1/auth/session", token=token)
    assert status == 204
    status, body, headers = await api.delete("/api/v1/auth/session", token=token)
    assert status == 401 and headers["WWW-Authenticate"] == "Bearer"


async def test_bad_authorization_header_and_anonymous_logout(api):
    status, body, _ = await api.delete("/api/v1/auth/session", headers={"Authorization": "Basic abc"})
    assert status == 401 and body["error"]["code"] == "unauthorized"
    status, _, _ = await api.delete("/api/v1/auth/session")
    assert status == 401


async def test_login_creation_is_rate_limited(api, settings):
    statuses = [(await api.post("/api/v1/auth/logins"))[0] for _ in range(settings.api_login_rate_limit + 1)]
    assert statuses[:-1] == [201] * settings.api_login_rate_limit
    assert statuses[-1] == 429


async def test_login_unavailable_without_bot_username(services):
    client = await ApiClient.start(services, app=create_app(services))
    try:
        status, body, _ = await client.post("/api/v1/auth/logins")
    finally:
        await client.close()
    assert status == 503 and body["error"]["code"] == "login_unavailable"


# --- бот ---------------------------------------------------------------------------------

async def test_bot_confirms_login(harness):
    services = harness.services
    login = await services.auth.start_login()
    await harness.send(USER, f"/start login_{login.id}")
    assert "Вход в приложение" in harness.last_text(USER)
    await harness.press(USER, harness.button_data(USER, "✅ Войти"))
    session = (await services.auth.exchange(login.id, login.secret)).session
    assert session.user_id == USER
    identity = await services.accounts.find("telegram", str(USER))
    assert identity.user_id == USER and identity.display == f"U{USER}"


async def test_bot_denies_login_and_reports_expired_links(harness, clock):
    services = harness.services
    login = await services.auth.start_login()
    await harness.send(USER, f"/start login_{login.id}")
    await harness.press(USER, harness.button_data(USER, "Отклонить"))
    with pytest.raises(LoginDenied):
        await services.auth.exchange(login.id, login.secret)
    stale = await services.auth.start_login()
    clock.set(NOW + timedelta(hours=1))
    await harness.send(USER, f"/start login_{stale.id}")
    assert "устарела" in harness.last_text(USER)


async def test_plain_start_still_shows_welcome(harness):
    await harness.send(USER, "/start")
    assert "Вход в приложение" not in harness.last_text(USER)
