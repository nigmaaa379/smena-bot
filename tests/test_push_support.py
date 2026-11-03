"""Этап 5: push-уведомления (токены устройств, APNs, FCM) и поддержка (обращения и ответы)."""
import base64
import json
from datetime import datetime

import pytest
from aiogram.types import Chat, Message, User as TgUser
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

from smena_bot.api.app import create_app
from smena_bot.bot.handlers import admin as bot_admin
from smena_bot.bot.notifier import TelegramNotifier
from smena_bot.services.container import Services
from smena_bot.services.push import (ApnsSender, Device, FakePushSender, FcmSender, PushMessage, Result,
                                     message_from_text)
from tests.api_client import ApiClient
from tests.factories import make_employer, make_shift, make_worker

ADMIN, EMPLOYER, WORKER = 999, 200, 100
IOS_TOKEN = "ab" * 32
ANDROID_TOKEN = "fcm-token:" + "x" * 40


def _b64(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


@pytest.fixture
def fake_push():
    return {"ios": FakePushSender("ios"), "android": FakePushSender("android")}


@pytest.fixture
def services(db, clock, settings, fake_push):
    return Services.build(db, clock, settings, push=fake_push)


@pytest.fixture
async def telegram_api(harness):
    services = harness.services
    app = create_app(services, notifier=TelegramNotifier(harness.bot, services), bot_username="smena_test_bot")
    client = await ApiClient.start(services, app=app)
    yield client, harness
    await client.close()


# --- Текст пуша ---

def test_message_from_bot_text():
    msg = message_from_text("🆕 Новая смена в вашем городе\n\n<b>Официант</b> &amp; бармен\n3 000 ₽")
    assert msg.title == "🆕 Новая смена в вашем городе"
    assert msg.body == "Официант & бармен\n3 000 ₽"
    single = message_from_text("✅ Компания проверена! Теперь можно публиковать смены.")
    assert single.title == "НаСмену" and single.body.startswith("✅ Компания проверена")
    long = message_from_text("Заголовок\n" + "а" * 1000)
    assert len(long.body) == 300 and long.body.endswith("…")


# --- Регистрация устройств ---

async def test_register_devices_validation_and_moves(api, services, fake_push):
    await make_worker(services, user_id=WORKER)
    await make_employer(services, user_id=EMPLOYER)
    worker = await api.login(WORKER)
    status, body, _ = await api.post("/api/v1/devices", {"platform": "ios", "token": "nope"}, token=worker)
    assert status == 422 and body["error"]["details"][0]["field"] == "token"
    status, body, _ = await api.post("/api/v1/devices", {"platform": "windows", "token": IOS_TOKEN}, token=worker)
    assert status == 422
    status, body, _ = await api.post("/api/v1/devices", {"platform": "ios", "token": IOS_TOKEN.upper(),
                                                         "environment": "sandbox", "app_version": "1.4 (12)"},
                                     token=worker)
    assert status == 200 and body["data"] == {"platform": "ios", "provider": "apns", "environment": "sandbox",
                                              "push_enabled": True}
    status, _, _ = await api.post("/api/v1/devices", {"platform": "android", "token": ANDROID_TOKEN}, token=worker)
    assert status == 200
    devices = await services.push.devices(WORKER)
    assert [(d.platform, d.token, d.environment) for d in devices] == [
        ("ios", IOS_TOKEN, "sandbox"), ("android", ANDROID_TOKEN, "production")]
    assert await services.push.send(WORKER, PushMessage("Тест", "Текст")) == 2

    # Тот же телефон вошёл в другой аккаунт — токен переезжает.
    employer = await api.login(EMPLOYER)
    await api.post("/api/v1/devices", {"platform": "ios", "token": IOS_TOKEN}, token=employer)
    assert [d.platform for d in await services.push.devices(WORKER)] == ["android"]
    assert [d.token for d in await services.push.devices(EMPLOYER)] == [IOS_TOKEN]

    # Отвергнутый платформой токен удаляется.
    fake_push["android"].invalid.add(ANDROID_TOKEN)
    assert await services.push.send(WORKER, PushMessage("Тест", "Текст")) == 0
    assert await services.push.devices(WORKER) == []

    status, _, _ = await api.delete(f"/api/v1/devices/{IOS_TOKEN}", token=employer)
    assert status == 204 and await services.push.devices(EMPLOYER) == []


async def test_logout_and_account_deletion_forget_devices(api, services):
    await make_worker(services, user_id=WORKER)
    token = await api.login(WORKER)
    await api.post("/api/v1/devices", {"platform": "android", "token": ANDROID_TOKEN}, token=token)
    await api.delete("/api/v1/auth/session", token=token)
    assert await services.push.devices(WORKER) == []
    token = await api.login(WORKER)
    await api.post("/api/v1/devices", {"platform": "android", "token": ANDROID_TOKEN}, token=token)
    status, _, _ = await api.delete("/api/v1/me", token=token)
    assert status == 204 and await services.push.devices(WORKER) == []


async def test_meta_reports_push_platforms(api):
    _, body, _ = await api.get("/api/v1/meta")
    assert body["data"]["push"] == {"ios": True, "android": True, "rustore": False}
    assert [t["code"] for t in body["data"]["support"]["topics"]][0] == "payment"
    assert body["data"]["support"]["message_min"] == 10


async def test_without_keys_push_is_off(db, clock, settings):
    services = Services.build(db, clock, settings)
    assert services.push.platforms == {"ios": False, "android": False, "rustore": False}
    assert await services.push.send(WORKER, PushMessage("a", "b")) == 0


# --- Уведомления бота дублируются пушем ---

async def test_notifications_also_go_to_devices(telegram_api, services, fake_push, clock):
    api, harness = telegram_api
    await make_employer(services, user_id=EMPLOYER)
    await make_worker(services, user_id=WORKER)
    shift = await make_shift(services)
    employer = await api.login(EMPLOYER)
    await api.post("/api/v1/devices", {"platform": "ios", "token": IOS_TOKEN}, token=employer)
    worker = await api.login(WORKER)
    await api.post(f"/api/v1/shifts/{shift.id}/bookings", token=worker)
    assert "записался" in harness.last_text(EMPLOYER)
    device, message = fake_push["ios"].sent[-1]
    assert device.user_id == EMPLOYER and "записался" in (message.title + message.body)
    assert "<" not in message.body


async def test_account_without_telegram_gets_push(services, fake_push, harness):
    account = await services.accounts.sign_in("email", "nopush@example.com")
    await services.push.register(account, "android", ANDROID_TOKEN)
    assert await bot_admin.safe_send(harness.bot, account, "💬 Ответ поддержки\nТекст ответа")
    assert fake_push["android"].sent[-1][1].title == "💬 Ответ поддержки"


# --- APNs и FCM ---

async def test_apns_sender_signs_and_maps_errors():
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    calls, replies = [], [(200, ""), (410, '{"reason":"Unregistered"}'), (400, '{"reason":"BadDeviceToken"}'),
                          (500, '{"reason":"InternalServerError"}')]

    async def post(url, headers, body):
        calls.append((url, headers, json.loads(body)))
        return replies.pop(0)

    sender = ApnsSender(pem, "KEY123", "TEAM456", "ru.nasmenu.app", post=post, now=lambda: 1_800_000_000)
    device = Device(1, WORKER, "ios", IOS_TOKEN, "sandbox", "")
    message = PushMessage("Заголовок", "Текст", {"kind": "support"})
    assert await sender.send(device, message) is Result.OK
    url, headers, payload = calls[0]
    assert url == f"https://api.sandbox.push.apple.com/3/device/{IOS_TOKEN}"
    assert headers["apns-topic"] == "ru.nasmenu.app" and headers["apns-push-type"] == "alert"
    assert payload == {"aps": {"alert": {"title": "Заголовок", "body": "Текст"}, "sound": "default"}, "kind": "support"}
    head, claims, sig = headers["authorization"].removeprefix("bearer ").split(".")
    assert json.loads(_b64(head)) == {"alg": "ES256", "kid": "KEY123"}
    assert json.loads(_b64(claims)) == {"iss": "TEAM456", "iat": 1_800_000_000}
    raw = _b64(sig)
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    key.public_key().verify(der, f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))
    assert await sender.send(device, message) is Result.INVALID
    assert await sender.send(device, message) is Result.INVALID
    assert await sender.send(device, message) is Result.ERROR
    assert len({c[1]["authorization"] for c in calls}) == 1   # токен провайдера переиспользуется


async def test_fcm_sender_oauth_and_errors():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()
    account = {"project_id": "nasmenu", "client_email": "push@nasmenu.iam.gserviceaccount.com", "private_key": pem}
    calls = []
    sends = [(200, '{"name":"projects/nasmenu/messages/1"}'), (404, '{"error":{"status":"NOT_FOUND"}}'),
             (400, '{"error":{"message":"bad","details":[{"errorCode":"UNREGISTERED"}]}}'),
             (503, '{"error":{"message":"unavailable"}}')]

    async def post(url, headers, body):
        calls.append((url, headers, body))
        if url == "https://oauth2.googleapis.com/token":
            return 200, '{"access_token":"ya29.token","expires_in":3600}'
        return sends.pop(0)

    sender = FcmSender(account, post=post, now=lambda: 1_800_000_000)
    device = Device(2, WORKER, "android", ANDROID_TOKEN, "production", "")
    assert await sender.send(device, PushMessage("Заголовок", "Текст", {"ticket_id": "5"})) is Result.OK
    token_call, send_call = calls
    form = dict(p.split("=", 1) for p in token_call[2].decode().split("&"))
    head, claims, sig = form["assertion"].split(".")
    key.public_key().verify(_b64(sig), f"{head}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
    assert json.loads(_b64(claims))["scope"] == "https://www.googleapis.com/auth/firebase.messaging"
    assert send_call[0] == "https://fcm.googleapis.com/v1/projects/nasmenu/messages:send"
    assert send_call[1]["authorization"] == "Bearer ya29.token"
    body = json.loads(send_call[2])["message"]
    assert body["token"] == ANDROID_TOKEN and body["notification"] == {"title": "Заголовок", "body": "Текст"}
    assert body["data"] == {"ticket_id": "5"} and body["android"]["notification"]["channel_id"] == "events"
    assert await sender.send(device, PushMessage("a", "b")) is Result.INVALID
    assert await sender.send(device, PushMessage("a", "b")) is Result.INVALID
    assert await sender.send(device, PushMessage("a", "b")) is Result.ERROR
    assert sum(1 for c in calls if "oauth2" in c[0]) == 1   # access token кэшируется


# --- Поддержка ---

async def test_support_ticket_flow(api, services):
    await make_worker(services, user_id=WORKER)
    user = await api.login(WORKER)
    admin = await api.login(ADMIN)
    status, body, _ = await api.post("/api/v1/support/tickets", {"topic": "payment", "message": "мало"}, token=user)
    assert status == 422 and body["error"]["details"][0]["field"] == "message"
    status, body, _ = await api.post("/api/v1/support/tickets", {"topic": "nope", "message": "x" * 20}, token=user)
    assert status == 422
    status, body, _ = await api.post("/api/v1/support/tickets", {
        "topic": "payment", "message": "Не пришла выплата за смену 12 июня, проверьте пожалуйста."}, token=user)
    assert status == 201
    ticket = body["data"]
    assert ticket["status"] == "open" and ticket["topic_title"] == "Оплата и выплаты"
    assert ticket["subject"].startswith("Не пришла выплата") and len(ticket["messages"]) == 1
    assert "support_message" in api.notifier.names()

    status, body, _ = await api.get("/api/v1/admin/support", token=user)
    assert status == 403
    _, body, _ = await api.get("/api/v1/admin/support", token=admin)
    assert body["meta"]["open"] == 1 and body["data"][0]["user"]["name"] == "Иван Петров"
    status, body, _ = await api.post(f"/api/v1/admin/support/{ticket['id']}/reply",
                                     {"message": "Выплата ушла сегодня, придёт в течение часа."}, token=admin)
    assert status == 200 and body["data"]["status"] == "answered"
    assert "support_reply" in api.notifier.names()

    _, me, _ = await api.get("/api/v1/me", token=user)
    assert me["data"]["support_unread"] == 1
    _, body, _ = await api.get("/api/v1/support/tickets", token=user)
    assert body["meta"]["unread"] == 1 and body["data"][0]["unread"] is True
    assert body["data"][0]["last_message"]["author"] == "support"
    _, body, _ = await api.get(f"/api/v1/support/tickets/{ticket['id']}", token=user)
    assert [m["author"] for m in body["data"]["messages"]] == ["user", "support"]
    _, me, _ = await api.get("/api/v1/me", token=user)
    assert me["data"]["support_unread"] == 0

    _, body, _ = await api.post(f"/api/v1/support/tickets/{ticket['id']}/close", token=user)
    assert body["data"]["status"] == "closed"
    _, body, _ = await api.post(f"/api/v1/support/tickets/{ticket['id']}/messages", {"message": "Всё ещё нет"},
                                token=user)
    assert body["data"]["status"] == "open" and len(body["data"]["messages"]) == 3

    # Чужое обращение не видно.
    await make_employer(services, user_id=EMPLOYER)
    other = await api.login(EMPLOYER)
    status, _, _ = await api.get(f"/api/v1/support/tickets/{ticket['id']}", token=other)
    assert status == 404


async def test_support_without_profile_and_open_limit(api):
    token = await api.login(555)   # вход без анкеты
    for n in range(5):
        status, _, _ = await api.post("/api/v1/support/tickets", {"message": f"Не получается зарегистрироваться {n}"},
                                      token=token)
        assert status == 201
    status, body, _ = await api.post("/api/v1/support/tickets", {"message": "Ещё одно обращение сюда"}, token=token)
    assert status == 409


async def test_support_in_telegram_admin_replies_by_reply(telegram_api, services, fake_push):
    api, harness = telegram_api
    await make_worker(services, user_id=WORKER)
    user = await api.login(WORKER)
    await api.post("/api/v1/devices", {"platform": "ios", "token": IOS_TOKEN}, token=user)
    _, body, _ = await api.post("/api/v1/support/tickets", {
        "topic": "documents", "message": "Не открывается акт по смене, пишет ошибку."}, token=user)
    ticket_id = body["data"]["id"]
    forwarded = harness.last_text(ADMIN)
    assert forwarded.startswith(f"🆘 Обращение №{ticket_id} · Документы") and "Не открывается акт" in forwarded

    bot_message = Message(message_id=900, date=datetime.now(), chat=Chat(id=ADMIN, type="private"),
                          from_user=TgUser(id=42, is_bot=True, first_name="bot"), text=forwarded)
    await harness._feed(message=harness._message(ADMIN, text="Обновите приложение — исправили.",
                                                 reply_to_message=bot_message))
    assert f"Ответ по обращению №{ticket_id} отправлен" in harness.last_text(ADMIN)
    assert "Обновите приложение" in harness.last_text(WORKER)
    assert fake_push["ios"].sent[-1][1].title == f"💬 Ответ поддержки по обращению №{ticket_id}"
    ticket = await services.support.get_for(WORKER, ticket_id, mark_read=False)
    assert ticket.status == "answered" and ticket.messages[-1].channel == "telegram"

    # Не администратор, ответивший на такое же сообщение, ответ в обращение не добавит.
    await harness._feed(message=harness._message(WORKER, text="Я не админ", reply_to_message=bot_message))
    assert len((await services.support.admin_get(ticket_id)).messages) == 2
