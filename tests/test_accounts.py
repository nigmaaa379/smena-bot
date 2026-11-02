"""Аккаунты не из Telegram: вход по почте и SMS, Яндекс ID, VK ID, Apple, привязка способов, токены."""
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import pytest

from smena_bot.bot.handlers.admin import safe_send
from smena_bot.config import Settings
from smena_bot.db import MIGRATIONS, Database
from smena_bot.services.accounts import ACCOUNT_ID_BASE
from smena_bot.services.apple import AppleTokenInvalid, AppleVerifier
from smena_bot.services.auth import digest
from smena_bot.services.container import Services
from tests import apple_keys
from tests.api_client import ApiClient
from tests.conftest import NOW

TG = 4242
EMAIL = "Ivan.Petrov@Yandex.ru"
WORKER_FORM = {"role": "worker", "consent": True, "full_name": "Иван Петров", "birth_date": "2001-03-05",
               "phone": "+79781234567", "city": "Симферополь", "inn": "500100732259"}


def last_code(api, channel: str, destination: str) -> str:
    return api.context.services.otp.senders[channel].last_code(destination)


async def otp_login(api, channel: str = "email", destination: str = EMAIL) -> dict:
    status, body, _ = await api.post("/api/v1/auth/otp", {"channel": channel, "destination": destination})
    assert status == 201, body
    challenge = body["data"]
    normalized = destination.strip().lower() if channel == "email" else "+79781234567"
    code = last_code(api, channel, normalized)
    status, body, _ = await api.post(f"/api/v1/auth/otp/{challenge['id']}/session", {"code": code})
    assert status == 201, body
    return body["data"]


async def oauth_flow(api, provider: str, *, token: str | None = None) -> tuple[dict, dict]:
    path = f"/api/v1/me/identities/oauth/{provider}" if token else f"/api/v1/auth/oauth/{provider}"
    status, body, _ = await api.post(path, token=token)
    assert status == 201, body
    login = body["data"]
    url = urlparse(login["authorize_url"])
    status, _, headers = await api.request("GET", url.path + "?" + url.query, headers={})
    assert status == 302
    back = urlparse(headers["Location"])
    assert f"{back.scheme}:" == "nasmenu:" and login["callback_scheme"] == "nasmenu"
    return login, {k: v[0] for k, v in parse_qs(back.query).items()}


# --- почта и SMS ---------------------------------------------------------------------------

async def test_email_code_login_creates_account_once(api):
    first = await otp_login(api)
    assert first["user_id"] > ACCOUNT_ID_BASE and first["method"] == "email"
    assert first["refresh_token"] and first["token_type"] == "Bearer"
    api.context.services.clock.advance(timedelta(minutes=2))
    second = await otp_login(api, destination="  ivan.petrov@yandex.ru ")
    assert second["user_id"] == first["user_id"]
    status, body, _ = await api.get("/api/v1/me", token=second["access_token"])
    me = body["data"]
    assert me["registered"] is False and me["telegram_id"] is None
    assert me["identities"][0]["provider"] == "email" and me["identities"][0]["display"] == "ivan.petrov@yandex.ru"
    assert me["prefill"]["email"] == "ivan.petrov@yandex.ru"


async def test_email_account_registers_and_works(api):
    session = await otp_login(api)
    status, body, _ = await api.post("/api/v1/me/registration", WORKER_FORM, token=session["access_token"])
    assert status == 201, body
    assert body["data"]["profile"]["full_name"] == "Иван Петров"
    assert body["data"]["user_id"] == session["user_id"]


async def test_phone_code_login_normalizes_number(api):
    status, body, _ = await api.post("/api/v1/auth/otp", {"channel": "phone", "destination": "8 (978) 123-45-67"})
    assert status == 201
    assert body["data"]["masked_destination"] == "+7••••••4567" and body["data"]["code_length"] == 6
    api.context.services.clock.advance(timedelta(minutes=2))
    session = await otp_login(api, "phone", "+7 978 123 45 67")
    _, body, _ = await api.get("/api/v1/me", token=session["access_token"])
    assert body["data"]["prefill"]["phone"] == "+79781234567"


async def test_code_validation_and_attempt_limit(api, settings):
    status, body, _ = await api.post("/api/v1/auth/otp", {"channel": "email", "destination": "нет-почты"})
    assert status == 422 and body["error"]["details"][0]["field"] == "destination"
    status, body, _ = await api.post("/api/v1/auth/otp", {"channel": "fax", "destination": "1"})
    assert status == 422
    _, body, _ = await api.post("/api/v1/auth/otp", {"channel": "email", "destination": EMAIL})
    path = f"/api/v1/auth/otp/{body['data']['id']}/session"
    for left in range(settings.otp_max_attempts - 1, 0, -1):
        status, body, _ = await api.post(path, {"code": "000000"})
        assert status == 422 and body["error"]["code"] == "otp_invalid" and str(left) in body["error"]["message"]
    status, body, _ = await api.post(path, {"code": "000000"})
    assert status == 410 and body["error"]["code"] == "otp_expired"
    real = last_code(api, "email", EMAIL.lower())
    status, body, _ = await api.post(path, {"code": real})
    assert status == 410  # сгоревший код не оживает даже с верными цифрами


async def test_code_expires_and_is_single_use(api, clock, settings):
    _, body, _ = await api.post("/api/v1/auth/otp", {"channel": "email", "destination": EMAIL})
    path = f"/api/v1/auth/otp/{body['data']['id']}/session"
    code = last_code(api, "email", EMAIL.lower())
    clock.set(NOW + timedelta(seconds=settings.otp_ttl_s + 1))
    status, body, _ = await api.post(path, {"code": code})
    assert status == 410
    _, body, _ = await api.post("/api/v1/auth/otp", {"channel": "email", "destination": EMAIL})
    path = f"/api/v1/auth/otp/{body['data']['id']}/session"
    code = last_code(api, "email", EMAIL.lower())
    assert (await api.post(path, {"code": code}))[0] == 201
    assert (await api.post(path, {"code": code}))[0] == 410
    assert (await api.post("/api/v1/auth/otp/" + "x" * 24 + "/session", {"code": code}))[0] == 404


async def test_code_resend_throttling(api, clock, settings):
    assert (await api.post("/api/v1/auth/otp", {"channel": "email", "destination": EMAIL}))[0] == 201
    status, body, headers = await api.post("/api/v1/auth/otp", {"channel": "email", "destination": EMAIL})
    assert status == 429 and body["error"]["code"] == "otp_throttled" and int(headers["Retry-After"]) <= 61
    for _ in range(settings.otp_max_per_hour - 1):
        clock.advance(timedelta(seconds=settings.otp_resend_s + 1))
        assert (await api.post("/api/v1/auth/otp", {"channel": "email", "destination": EMAIL}))[0] == 201
    clock.advance(timedelta(seconds=settings.otp_resend_s + 1))
    status, body, _ = await api.post("/api/v1/auth/otp", {"channel": "email", "destination": EMAIL})
    assert status == 429 and "Слишком много кодов" in body["error"]["message"]


async def test_daily_budget_closes_channel(db, clock):
    services = Services.build(db, clock, Settings(bot_token="x", sms_sender="fake", otp_daily_limit=2))
    await services.otp.start("phone", "+79780000001")
    await services.otp.start("phone", "+79780000002")
    from smena_bot.services.otp import ChannelUnavailable

    with pytest.raises(ChannelUnavailable):
        await services.otp.start("phone", "+79780000003")
    clock.advance(timedelta(days=1, seconds=1))
    assert (await services.otp.start("phone", "+79780000003")).masked.endswith("0003")


async def test_codes_are_stored_hashed(api):
    _, body, _ = await api.post("/api/v1/auth/otp", {"channel": "email", "destination": EMAIL})
    code = last_code(api, "email", EMAIL.lower())
    row = await api.context.services.db.fetchone("SELECT * FROM otp_challenges")
    assert code not in str(tuple(row)) and row["code_hash"] == digest(f"{body['data']['id']}:{code}")


async def test_methods_unavailable_without_configuration(db, clock):
    services = Services.build(db, clock, Settings(bot_token="42:TEST", npd_check="fake"))
    client = await ApiClient.start(services)
    try:
        status, body, _ = await client.post("/api/v1/auth/otp", {"channel": "email", "destination": EMAIL})
        assert status == 503 and body["error"]["code"] == "method_unavailable"
        assert (await client.post("/api/v1/auth/oauth/yandex"))[0] == 503
        assert (await client.post("/api/v1/auth/apple", {"identity_token": "x", "nonce": "n"}))[0] == 503
        _, body, _ = await client.get("/api/v1/meta")
        assert body["data"]["auth"]["methods"] == ["telegram"]
    finally:
        await client.close()


async def test_meta_lists_configured_methods(api):
    _, body, _ = await api.get("/api/v1/meta")
    assert body["data"]["auth"] == {"methods": ["telegram", "email", "phone", "yandex", "vk", "apple"],
                                    "otp_length": 6, "otp_resend_s": 60}


# --- Яндекс ID и VK ID ---------------------------------------------------------------------

@pytest.mark.parametrize("provider", ["yandex", "vk"])
async def test_oauth_login_flow(api, provider):
    login, back = await oauth_flow(api, provider)
    assert back["login"] == login["id"] and back["code"]
    path = f"/api/v1/auth/logins/{login['id']}/session"
    status, _, _ = await api.post(path, {"secret": login["secret"]})
    assert status == 404  # без кода завершения секрет бесполезен (защита от подмены входа)
    status, _, _ = await api.post(path, {"secret": login["secret"], "code": "wrong" * 5})
    assert status == 404
    status, body, _ = await api.post(path, {"secret": login["secret"], "code": back["code"]})
    assert status == 201 and body["data"]["method"] == provider and body["data"]["user_id"] > ACCOUNT_ID_BASE
    _, me, _ = await api.get("/api/v1/me", token=body["data"]["access_token"])
    assert me["data"]["prefill"]["full_name"] == "Тестов Тест Тестович"
    assert me["data"]["prefill"]["birth_date"] == "1999-04-12"
    assert (await api.post(path, {"secret": login["secret"], "code": back["code"]}))[0] == 409


async def test_oauth_authorize_url_uses_pkce(services):
    from smena_bot.services.oauth import VkProvider, YandexProvider, code_challenge

    url = YandexProvider("cid", "secret").authorize_url(state="s" * 24, code_challenge=code_challenge("v"),
                                                        redirect_uri="https://api.nasmenu.ru/cb")
    query = parse_qs(urlparse(url).query)
    assert url.startswith("https://oauth.yandex.ru/authorize?")
    assert query["code_challenge_method"] == ["S256"] and query["state"] == ["s" * 24]
    assert "secret" not in url
    vk = parse_qs(urlparse(VkProvider("51").authorize_url(state="s" * 24, code_challenge="c",
                                                         redirect_uri="https://x/cb")).query)
    assert vk["scope"] == ["email phone"] and vk["client_id"] == ["51"]


async def test_oauth_cancel_and_unknown_state(api):
    _, body, _ = await api.post("/api/v1/auth/oauth/yandex")
    login = body["data"]
    status, _, headers = await api.request(
        "GET", f"/api/v1/auth/oauth/yandex/callback?state={login['id']}&error=access_denied")
    assert status == 302 and "error=cancelled" in headers["Location"]
    status, body, _ = await api.post(f"/api/v1/auth/logins/{login['id']}/session", {"secret": login["secret"]})
    assert status == 403 and body["error"]["code"] == "login_denied"
    status, _, headers = await api.request("GET", "/api/v1/auth/oauth/vk/callback?state=" + "z" * 24 + "&code=x")
    assert status == 302 and "error=expired" in headers["Location"]
    assert (await api.post("/api/v1/auth/oauth/google"))[0] == 404


async def test_oauth_callback_cannot_be_replayed_on_other_provider(api):
    _, body, _ = await api.post("/api/v1/auth/oauth/yandex")
    state = body["data"]["id"]
    status, _, headers = await api.request("GET", f"/api/v1/auth/oauth/vk/callback?state={state}&code=fake-vk-x")
    assert "error=expired" in headers["Location"]


# --- Apple ---------------------------------------------------------------------------------

def apple_claims(**overrides) -> dict:
    import hashlib

    claims = {"iss": "https://appleid.apple.com", "aud": "ru.nasmenu.app", "sub": "001234.abcd",
              "exp": 2_000_000_000, "email": "x@privaterelay.appleid.com", "is_private_email": "true",
              "nonce": hashlib.sha256(b"raw-nonce").hexdigest()}
    claims.update(overrides)
    return claims


def apple_verifier(calls: list | None = None) -> AppleVerifier:
    async def fetch():
        if calls is not None:
            calls.append(1)
        return apple_keys.jwks()

    return AppleVerifier(Settings(bot_token="x", apple_audiences="ru.nasmenu.app, ru.nasmenu.app.dev"),
                         fetch_keys=fetch, now=lambda: 1_900_000_000)


async def test_apple_token_signature_and_claims():
    verifier = apple_verifier()
    identity = await verifier.verify(apple_keys.sign(apple_claims()), "raw-nonce")
    assert identity.subject == "001234.abcd" and identity.private_email is True
    for bad, nonce in [
        (apple_claims(aud="com.evil.app"), "raw-nonce"),
        (apple_claims(iss="https://evil.example"), "raw-nonce"),
        (apple_claims(exp=1_800_000_000), "raw-nonce"),
        (apple_claims(), "other-nonce"),
        (apple_claims(), ""),
    ]:
        with pytest.raises(AppleTokenInvalid):
            await verifier.verify(apple_keys.sign(bad), nonce)
    token = apple_keys.sign(apple_claims())
    head, body, sig = token.split(".")
    tampered_body = apple_keys.sign(apple_claims(sub="victim")).split(".")[1]
    for broken in (f"{head}.{tampered_body}.{sig}", "a.b", "e30.e30.AAAA", head + ".." + sig):
        with pytest.raises(AppleTokenInvalid):
            await verifier.verify(broken, "raw-nonce")


async def test_apple_unknown_kid_refetches_keys_rarely():
    calls: list = []
    verifier = apple_verifier(calls)
    await verifier.verify(apple_keys.sign(apple_claims()), "raw-nonce")
    with pytest.raises(AppleTokenInvalid):
        await verifier.verify(apple_keys.sign(apple_claims(), kid="rotated"), "raw-nonce")
    assert len(calls) == 1  # повторная загрузка ключей — не чаще раза в минуту


async def test_apple_login_over_http(api):
    payload = {"identity_token": "fake:apple-sub:me@icloud.com", "nonce": "n", "full_name": "Иван Петров"}
    status, body, _ = await api.post("/api/v1/auth/apple", payload)
    assert status == 201 and body["data"]["method"] == "apple"
    _, me, _ = await api.get("/api/v1/me", token=body["data"]["access_token"])
    assert me["data"]["prefill"]["full_name"] == "Иван Петров" and me["data"]["prefill"]["email"] == "me@icloud.com"
    again = await api.post("/api/v1/auth/apple", {"identity_token": "fake:apple-sub:", "nonce": "n"})
    assert again[1]["data"]["user_id"] == body["data"]["user_id"]


# --- токены --------------------------------------------------------------------------------

async def test_refresh_rotation_and_reuse_detection(api, clock):
    session = await otp_login(api)
    status, body, _ = await api.post("/api/v1/auth/refresh", {"refresh_token": session["refresh_token"]})
    assert status == 200 and body["data"]["user_id"] == session["user_id"]
    rotated = body["data"]
    assert rotated["refresh_token"] != session["refresh_token"]
    assert (await api.get("/api/v1/me", token=session["access_token"]))[0] == 401  # старый access отозван
    assert (await api.get("/api/v1/me", token=rotated["access_token"]))[0] == 200
    clock.advance(timedelta(minutes=5))
    # Старый refresh всплыл после ротации — похоже на кражу: сессия закрывается целиком.
    assert (await api.post("/api/v1/auth/refresh", {"refresh_token": session["refresh_token"]}))[0] == 401
    assert (await api.get("/api/v1/me", token=rotated["access_token"]))[0] == 401
    assert (await api.post("/api/v1/auth/refresh", {"refresh_token": rotated["refresh_token"]}))[0] == 401


async def test_refresh_retry_within_grace_is_not_theft(api):
    session = await otp_login(api)
    first = await api.post("/api/v1/auth/refresh", {"refresh_token": session["refresh_token"]})
    retry = await api.post("/api/v1/auth/refresh", {"refresh_token": session["refresh_token"]})
    assert first[0] == 200 and retry[0] == 200  # ответ на первый запрос потерялся — клиент повторил
    assert (await api.get("/api/v1/me", token=retry[1]["data"]["access_token"]))[0] == 200
    assert (await api.post("/api/v1/auth/refresh", {"refresh_token": "x" * 40}))[0] == 401
    assert (await api.post("/api/v1/auth/refresh", {}))[0] == 422


async def test_short_access_token_expires_and_refresh_extends(db, clock):
    services = Services.build(db, clock, Settings(bot_token="42:TEST", npd_check="fake", email_sender="fake"))
    session = await services.auth.create_session(ACCOUNT_ID_BASE + 7, "email")
    assert session.expires_at == NOW + timedelta(minutes=60)
    clock.set(NOW + timedelta(minutes=61))
    assert await services.auth.resolve(session.token) is None
    renewed = await services.auth.refresh(session.refresh_token)
    assert renewed.refresh_expires_at == NOW + timedelta(minutes=61, days=60)
    assert (await services.auth.resolve(renewed.token)).user_id == ACCOUNT_ID_BASE + 7
    clock.set(NOW + timedelta(days=200))
    assert await services.auth.refresh(renewed.refresh_token) is None


# --- привязка способов входа ---------------------------------------------------------------

async def link_telegram(api, token: str, telegram_id: int):
    status, body, _ = await api.post("/api/v1/me/identities/telegram", token=token)
    assert status == 201, body
    login = body["data"]
    assert await api.context.services.auth.approve(login["id"], telegram_id, "@ivan")
    return await api.post(f"/api/v1/auth/logins/{login['id']}/session", {"secret": login["secret"]})


async def test_link_telegram_to_email_account_and_notify_there(api, harness):
    session = await otp_login(api)
    token = session["access_token"]
    await api.post("/api/v1/me/registration", WORKER_FORM, token=token)
    status, body, _ = await link_telegram(api, token, TG)
    assert status == 200 and body["data"]["status"] == "linked"
    assert body["data"]["identity"]["provider"] == "telegram" and body["data"]["identity"]["display"] == "@ivan"
    _, me, _ = await api.get("/api/v1/me", token=token)
    assert me["data"]["telegram_id"] == TG
    # Вход через этот Telegram открывает тот же аккаунт.
    assert (await api.context.services.auth.create_session(TG)).user_id == TG  # прямой вызов не резолвит
    tg_token = await api.login(TG)
    _, me2, _ = await api.get("/api/v1/me", token=tg_token)
    assert me2["data"]["user_id"] == session["user_id"]
    # Бот не предлагает регистрацию заново и пересылает уведомления в привязанный чат.
    await harness.send(TG, "/start")
    assert "привязан к аккаунту в приложении" in harness.last_text(TG)
    assert await safe_send(harness.bot, session["user_id"], "тест")
    assert harness.session.requests[-1].chat_id == TG


async def test_notifications_skip_accounts_without_telegram(api, harness):
    session = await otp_login(api)
    assert await safe_send(harness.bot, session["user_id"], "тест") is False


async def test_link_conflicts_and_unlink_rules(api):
    tg_token = await api.login(TG)
    session = await otp_login(api)
    status, body, _ = await link_telegram(api, session["access_token"], TG)
    assert status == 409  # этот Telegram уже вошёл и стал отдельным аккаунтом
    api.context.services.clock.advance(timedelta(minutes=2))
    # Почта, привязанная к другому аккаунту, не перехватывается.
    _, body, _ = await api.post("/api/v1/me/identities/otp", {"channel": "email", "destination": EMAIL},
                                token=tg_token)
    challenge = body["data"]["id"]
    code = last_code(api, "email", EMAIL.lower())
    status, body, _ = await api.post(f"/api/v1/me/identities/otp/{challenge}", {"code": code}, token=tg_token)
    assert status == 409
    # Telegram-аккаунт привязывает телефон; Telegram отвязать нельзя, телефон — можно.
    _, body, _ = await api.post("/api/v1/me/identities/otp", {"channel": "phone", "destination": "+79781234567"},
                                token=tg_token)
    code = last_code(api, "phone", "+79781234567")
    status, body, _ = await api.post(f"/api/v1/me/identities/otp/{body['data']['id']}", {"code": code}, token=tg_token)
    assert status == 200 and body["data"]["identity"]["display"] == "+79781234567"
    _, body, _ = await api.get("/api/v1/me/identities", token=tg_token)
    telegram, phone = body["data"]
    assert telegram["removable"] is False and phone["removable"] is True
    assert (await api.delete(f"/api/v1/me/identities/{telegram['id']}", token=tg_token))[0] == 422
    assert (await api.delete(f"/api/v1/me/identities/{phone['id']}", token=tg_token))[0] == 204
    # Единственный способ входа отвязать нельзя; чужой — не найден.
    _, body, _ = await api.get("/api/v1/me/identities", token=session["access_token"])
    only = body["data"][0]["id"]
    assert (await api.delete(f"/api/v1/me/identities/{only}", token=session["access_token"]))[0] == 422
    assert (await api.delete(f"/api/v1/me/identities/{only}", token=tg_token))[0] == 404


async def test_link_code_cannot_be_used_to_log_in(api):
    tg_token = await api.login(TG)
    _, body, _ = await api.post("/api/v1/me/identities/otp", {"channel": "email", "destination": EMAIL},
                                token=tg_token)
    code = last_code(api, "email", EMAIL.lower())
    status, _, _ = await api.post(f"/api/v1/auth/otp/{body['data']['id']}/session", {"code": code})
    assert status == 404


async def test_link_oauth_and_apple(api):
    session = await otp_login(api)
    token = session["access_token"]
    login, back = await oauth_flow(api, "vk", token=token)
    status, body, _ = await api.post(f"/api/v1/auth/logins/{login['id']}/session",
                                     {"secret": login["secret"], "code": back["code"]})
    assert status == 200 and body["data"]["identity"]["provider"] == "vk"
    status, body, _ = await api.post("/api/v1/me/identities/apple",
                                     {"identity_token": "fake:a1:me@icloud.com", "nonce": "n"}, token=token)
    assert status == 200
    _, body, _ = await api.get("/api/v1/me/identities", token=token)
    assert [i["provider"] for i in body["data"]] == ["email", "vk", "apple"]
    status, body, _ = await api.post("/api/v1/me/identities/apple",
                                     {"identity_token": "fake:a2:", "nonce": "n"}, token=token)
    assert status == 409  # второй Apple ID к тому же аккаунту — только после отвязки первого
    assert (await api.post("/api/v1/me/identities/telegram"))[0] == 401


async def test_delete_account_frees_login_methods(api):
    session = await otp_login(api)
    await api.post("/api/v1/me/registration", WORKER_FORM, token=session["access_token"])
    assert (await api.delete("/api/v1/me", token=session["access_token"]))[0] == 204
    api.context.services.clock.advance(timedelta(minutes=2))
    again = await otp_login(api)
    assert again["user_id"] != session["user_id"]
    _, me, _ = await api.get("/api/v1/me", token=again["access_token"])
    assert me["data"]["registered"] is False


async def test_bot_registration_blocked_for_telegram_linked_elsewhere(api, harness):
    session = await otp_login(api)
    await link_telegram(api, session["access_token"], TG)
    from smena_bot.services.errors import ConflictError

    with pytest.raises(ConflictError):
        await api.context.services.users.register_worker(
            TG, full_name="Иван Петров", birth_date="05.03.2001", phone="+79781234567", city="Симферополь",
            inn="500100732259")


# --- миграция ------------------------------------------------------------------------------

async def test_migration_keeps_legacy_users_and_sessions(tmp_path, monkeypatch, clock):
    import smena_bot.db as dbmod

    path = str(tmp_path / "legacy.db")
    monkeypatch.setattr(dbmod, "MIGRATIONS", MIGRATIONS[:6])
    legacy = Database(path)
    await legacy.connect()
    await legacy.execute(
        """INSERT INTO users (id, role, full_name, phone, region, city, inn, consent_at, created_at)
           VALUES (777, 'worker', 'Иван', '+79781234567', 'Крым', 'Симферополь', '500100732259', ?, ?)""",
        (NOW.isoformat(), NOW.isoformat()))
    await legacy.execute(
        """INSERT INTO app_sessions (token_hash, telegram_id, created_at, expires_at, last_used_at)
           VALUES (?, 777, ?, ?, ?)""",
        (digest("legacy-token"), NOW.isoformat(), (NOW + timedelta(days=30)).isoformat(), NOW.isoformat()))
    await legacy.close()
    monkeypatch.setattr(dbmod, "MIGRATIONS", MIGRATIONS)
    db = Database(path)
    await db.connect()
    try:
        services = Services.build(db, clock, Settings(bot_token="x"))
        assert (await services.auth.resolve("legacy-token")).user_id == 777
        assert (await services.accounts.find("telegram", "777")).user_id == 777
        assert await services.accounts.telegram_chat(777) == 777
        new_id = await services.accounts.sign_in("email", "a@b.ru")
        assert new_id == ACCOUNT_ID_BASE + 1
    finally:
        await db.close()
