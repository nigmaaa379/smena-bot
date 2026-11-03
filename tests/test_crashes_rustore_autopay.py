"""Свои отчёты о падениях, RuStore Push для Android без сервисов Google и автопродление тарифа с карты."""
import json
from dataclasses import replace
from datetime import timedelta

import pytest

from smena_bot.config import Settings
from smena_bot.services import crashes as crash_mod
from smena_bot.services.container import Services
from smena_bot.services.payments import FakeProvider
from smena_bot.services.push import (Device, FakePushSender, PushMessage, Result, RuStoreSender,
                                     build_push_senders)
from smena_bot.services.wallet import credit_balance
from tests.api_client import ApiClient
from tests.conftest import NOW
from tests.factories import make_employer, make_worker

ADMIN, EMPLOYER, WORKER = 999, 200, 100
RUSTORE_TOKEN = "rs-" + "Ab9_-" * 10 + "=="

JAVA_STACK = """java.lang.IllegalStateException: Shift 42 not loaded
\tat ru.nasmenu.app.ui.ShiftScreen.render(ShiftScreen.kt:{line})
\tat ru.nasmenu.app.ui.ShiftScreen$lambda$3.invoke(ShiftScreen.kt:88)
\tat androidx.compose.runtime.Recomposer.run(Recomposer.kt:120)
"""


@pytest.fixture
def settings():
    return Settings(bot_token="42:TEST", admin_ids=frozenset({ADMIN}), access_ttl_min=60 * 24 * 60,
                    npd_check="fake", registry_fake=1, offer_required=0, payment_provider="fake",
                    early_access_min=0, payout_delay_h=0)


@pytest.fixture
def provider():
    return FakeProvider(auto_succeed=True)


@pytest.fixture
def fake_push():
    return {"ios": FakePushSender("ios"), "android": FakePushSender("android"), "rustore": FakePushSender("rustore")}


@pytest.fixture
def services(db, clock, settings, provider, fake_push):
    return Services.build(db, clock, settings, provider=provider, push=fake_push)


# --- отчёты о падениях ---------------------------------------------------------------------------

def crash(line=57, version="1.4.0 (40)", **kw):
    body = {"platform": "android", "kind": "crash", "title": "java.lang.IllegalStateException",
            "message": "Shift 42 not loaded", "stack": JAVA_STACK.format(line=line), "app_version": version,
            "os_version": "Android 14", "device": "Google Pixel 7"}
    body.update(kw)
    return body


def test_signature_ignores_line_numbers_and_addresses():
    a = crash_mod.signature("android", "crash", "java.lang.IllegalStateException", JAVA_STACK.format(line=57))
    b = crash_mod.signature("android", "crash", "java.lang.IllegalStateException", JAVA_STACK.format(line=99))
    c = crash_mod.signature("android", "anr", "java.lang.IllegalStateException", JAVA_STACK.format(line=57))
    assert a == b != c
    ios = "0   NaSmenu   0x0000000100a1b2c3 ShiftView.body.getter + 120\n1   SwiftUI   0x00000001 View.render + 8"
    ios2 = ios.replace("0x0000000100a1b2c3", "0x0000000100ffffff").replace("+ 120", "+ 64")
    assert crash_mod.signature("ios", "crash", "EXC_BAD_ACCESS", ios) == crash_mod.signature(
        "ios", "crash", "EXC_BAD_ACCESS", ios2)


async def test_crash_reports_api_grouping_admin_and_reopen(api, services, clock):
    await make_worker(services, user_id=WORKER)
    worker = await api.login(WORKER)
    admin = await api.login(ADMIN)
    status, body, _ = await api.post("/api/v1/crashes", crash())   # без входа
    assert status == 201 and body["data"]["new"] is True
    crash_id = body["data"]["id"]
    status, body, _ = await api.post("/api/v1/crashes", crash(line=60), token=worker)
    assert status == 201 and body["data"] == {"id": crash_id, "new": False}
    # Истёкшая сессия не мешает отправить отчёт: он примется анонимно.
    status, body, _ = await api.post("/api/v1/crashes", crash(), headers={"Authorization": "Bearer expired"})
    assert status == 201 and body["data"]["id"] == crash_id
    status, body, _ = await api.post("/api/v1/crashes", crash(platform="windows"))
    assert status == 422
    status, body, _ = await api.post("/api/v1/crashes", {"platform": "ios", "kind": "crash"})
    assert status == 422
    huge = crash(stack="x" * 70_000)
    status, _, _ = await api.post("/api/v1/crashes", huge)
    assert status == 413        # тело больше 64 КБ — приложение обрезает стек заранее

    status, _, _ = await api.get("/api/v1/admin/crashes", token=worker)
    assert status == 403
    status, body, _ = await api.get("/api/v1/admin/crashes?status=new", token=admin)
    assert status == 200 and body["meta"]["total"] == 1
    item = body["data"][0]
    assert item["count"] == 3 and item["platform"] == "android" and item["kind_title"] == "Падение"
    assert "stack" not in item
    status, body, _ = await api.get(f"/api/v1/admin/crashes/{crash_id}", token=admin)
    assert "ShiftScreen.render" in body["data"]["stack"] and body["data"]["user_id"] == WORKER

    # В Центре контроля — находка; отметили «Исправлено» — закрывается.
    await services.control.run()
    items, _ = await services.control.list_findings(status="open", code="app_crash", limit=10)
    assert len(items) == 1 and "IllegalStateException" in items[0]["title"]
    status, body, _ = await api.post(f"/api/v1/admin/crashes/{crash_id}", {"status": "resolved"}, token=admin)
    assert status == 200 and body["data"]["status"] == "resolved"
    await services.control.run()
    items, _ = await services.control.list_findings(status="open", code="app_crash", limit=10)
    assert items == []
    # Та же версия — остаётся решённым (старые устройства), новая версия — открывается снова.
    await api.post("/api/v1/crashes", crash())
    assert (await services.crashes.get(crash_id)).status == "resolved"
    status, body, _ = await api.post("/api/v1/crashes", crash(version="1.5.0 (41)"))
    assert body["data"]["new"] is True and (await services.crashes.get(crash_id)).status == "new"

    # Хранение: старые группы удаляются.
    clock.set(NOW + timedelta(days=crash_mod.RETENTION_DAYS + 1))
    assert await services.crashes.prune() == 1


async def test_crash_rate_limit(api):
    for _ in range(10):
        status, _, _ = await api.post("/api/v1/crashes", crash())
        assert status == 201
    status, body, _ = await api.post("/api/v1/crashes", crash())
    assert status == 429


async def test_ios_hang_report(services):
    report, fresh = await services.crashes.record(
        platform="ios", kind="hang", title="", stack="Hang 2.5s\n0 NaSmenu 0x1 MapView.update + 4",
        app_version="1.4 (12)", os_version="iOS 18.1", device="iPhone15,2")
    assert fresh and report.title == "Hang 2.5s" and report.kind_title == "Зависание"


# --- RuStore Push --------------------------------------------------------------------------------

async def test_rustore_device_registration_and_send(api, services, fake_push):
    await make_worker(services, user_id=WORKER)
    token = await api.login(WORKER)
    status, body, _ = await api.post("/api/v1/devices", {"platform": "android", "provider": "rustore",
                                                         "token": RUSTORE_TOKEN}, token=token)
    assert status == 200 and body["data"]["provider"] == "rustore" and body["data"]["push_enabled"] is True
    status, body, _ = await api.post("/api/v1/devices", {"platform": "ios", "provider": "rustore",
                                                         "token": "ab" * 32}, token=token)
    assert status == 422 and body["error"]["details"][0]["field"] == "provider"
    assert await services.push.send(WORKER, PushMessage("Новая смена", "Склад, 3000 ₽")) == 1
    assert [d.token for d, _ in fake_push["rustore"].sent] == [RUSTORE_TOKEN]
    assert not fake_push["android"].sent
    # Телефон получил Google Play Services — тот же аккаунт переходит на FCM другим токеном.
    await api.post("/api/v1/devices", {"platform": "android", "token": "fcm-token:" + "y" * 40}, token=token)
    assert {d.provider for d in await services.push.devices(WORKER)} == {"rustore", "fcm"}
    _, body, _ = await api.get("/api/v1/meta")
    assert body["data"]["push"] == {"ios": True, "android": True, "rustore": True}
    assert body["data"]["crashes"]["enabled"] is True


async def test_rustore_sender_format_and_errors():
    calls = []
    replies = [(200, "{}"), (404, '{"error":{"code":404,"message":"not found","status":"NOT_FOUND"}}'),
               (400, '{"error":{"code":400,"message":"invalid push token","status":"INVALID_ARGUMENT"}}'),
               (403, '{"error":{"code":403,"message":"bad key","status":"PERMISSION_DENIED"}}'),
               (200, "{}")]

    async def post(url, headers, body):
        calls.append((url, headers, body))
        return replies.pop(0)

    sender = RuStoreSender("proj-1", "svc-token", post=post)
    device = Device(1, WORKER, "android", RUSTORE_TOKEN, "production", "", provider="rustore")
    assert await sender.send(device, PushMessage("Заголовок", "Текст", {"shift_id": 7})) is Result.OK
    url, headers, raw = calls[0]
    assert url == "https://vkpns.rustore.ru/v1/projects/proj-1/messages:send"
    assert headers["authorization"] == "Bearer svc-token"
    message = json.loads(raw)["message"]
    assert message["token"] == RUSTORE_TOKEN and message["notification"] == {"title": "Заголовок", "body": "Текст"}
    assert message["data"] == {"shift_id": "7"} and message["android"]["notification"]["channel_id"] == "events"
    assert await sender.send(device, PushMessage("a", "b")) is Result.INVALID
    assert await sender.send(device, PushMessage("a", "b")) is Result.INVALID
    assert await sender.send(device, PushMessage("a", "b")) is Result.ERROR
    # Сообщение больше 4 КБ сокращается за счёт текста.
    assert await sender.send(device, PushMessage("a", "б" * 5000)) is Result.OK
    assert len(calls[-1][2]) <= 4096


def test_build_push_senders_with_rustore():
    base = Settings(bot_token="42:TEST")
    assert "rustore" not in build_push_senders(base)
    senders = build_push_senders(replace(base, rustore_project_id="p", rustore_service_token="t"))
    assert isinstance(senders["rustore"], RuStoreSender)
    assert set(build_push_senders(replace(base, push_fake=1))) == {"ios", "android", "rustore"}


# --- автопродление тарифа с карты -----------------------------------------------------------------

@pytest.fixture
async def company(services):
    employer = await make_employer(services, user_id=EMPLOYER)
    card = await services.wallet.start_card_binding(employer)
    assert card.status == "active"
    await credit_balance(services.db, NOW.isoformat(), EMPLOYER, 5978, kind="topup")
    await services.billing.change(EMPLOYER, "business")
    return card


async def test_autopay_renews_from_card_when_balance_is_short(services, provider, clock, company):
    autopay = await services.billing.set_autopay(EMPLOYER, True)
    assert autopay.enabled and autopay.card.id == company.id
    clock.set(NOW + timedelta(days=30, minutes=1))
    [event] = await services.billing.renew_due()
    assert event.event == "renewed" and event.via == "card" and event.card == company.title
    assert event.charged == 5978 and event.user.tariff_until == NOW + timedelta(days=60)
    assert provider.payment_requests[-1]["autopay"] and provider.payment_requests[-1]["total"] == 5978
    assert await services.billing.renew_due() == []
    history = await services.wallet.transactions(await services.users.require(EMPLOYER))
    autopays = [t for t in history if t.key.startswith("autopay-")]
    assert len(autopays) == 1 and autopays[0].amount == -5978 and autopays[0].method_title == company.title


async def test_autopay_declined_card_moves_to_start(services, provider, clock, company):
    await services.billing.set_autopay(EMPLOYER, True)
    provider.declined_cards.add(company.token)
    clock.set(NOW + timedelta(days=30, minutes=1))
    [event] = await services.billing.renew_due()
    assert event.event == "autopay_failed" and event.user.tariff == "start"
    from smena_bot.bot import messages

    text = messages.tariff_event(event.event, services.billing.subscription(event.user), via=event.via,
                                 card=event.card)
    assert "отклонил" in text and company.title in text


async def test_autopay_retries_while_provider_is_down(services, provider, clock, company):
    await services.billing.set_autopay(EMPLOYER, True)
    provider.unavailable = True
    clock.set(NOW + timedelta(days=30, minutes=1))
    assert await services.billing.renew_due() == []          # тариф пока сохраняется
    assert (await services.users.require(EMPLOYER)).tariff == "business"
    provider.unavailable = False
    clock.set(NOW + timedelta(days=30, hours=2))
    [event] = await services.billing.renew_due()
    assert event.event == "renewed" and event.via == "card"
    provider.unavailable = True
    clock.set(NOW + timedelta(days=60, minutes=1))             # следующий период: сбой дольше суток
    assert await services.billing.renew_due() == []
    clock.set(NOW + timedelta(days=61, hours=1))
    [event] = await services.billing.renew_due()
    assert event.event == "autopay_failed" and event.user.tariff == "start"


async def test_autopay_api_and_card_removal(api, services, company):
    token = await api.login(EMPLOYER)
    status, body, _ = await api.get("/api/v1/tariffs", token=token)
    assert body["data"]["autopay"] == {"available": True, "enabled": False, "card": None,
                                       "order": "balance_then_card"}
    status, body, _ = await api.post("/api/v1/tariffs/autopay", {"enabled": True}, token=token)
    assert status == 200 and body["data"]["autopay"]["enabled"]
    assert body["data"]["autopay"]["card"] == {"id": company.id, "title": company.title}
    status, body, _ = await api.post("/api/v1/tariffs/autopay", {"enabled": True, "method_id": 9999}, token=token)
    assert status == 404
    status, body, _ = await api.post("/api/v1/tariffs/autopay", {"enabled": "yes"}, token=token)
    assert status == 422
    # Удалили карту — автопродление выключено.
    status, _, _ = await api.delete(f"/api/v1/wallet/methods/{company.id}", token=token)
    assert status in (200, 204)
    _, body, _ = await api.get("/api/v1/tariffs", token=token)
    assert body["data"]["autopay"]["enabled"] is False
    status, body, _ = await api.post("/api/v1/tariffs/autopay", {"enabled": True}, token=token)
    assert status == 409 and "привяжите карту" in body["error"]["message"]


async def test_autopay_unavailable_without_provider(db, clock):
    services = Services.build(db, clock, Settings(bot_token="42:TEST", npd_check="fake", registry_fake=1))
    await make_employer(services, user_id=EMPLOYER)
    autopay = await services.billing.autopay(await services.users.require(EMPLOYER))
    assert not autopay.available and not autopay.enabled
    with pytest.raises(Exception):
        await services.billing.set_autopay(EMPLOYER, True)
