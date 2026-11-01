"""Действия в приложении доходят до второй стороны в Telegram теми же сообщениями, что и в боте."""
from datetime import timedelta

import pytest

from smena_bot.api.app import create_app
from smena_bot.bot.notifier import TelegramNotifier
from tests.api_client import ApiClient
from tests.factories import SIMF, make_employer, make_shift, make_worker

ADMIN, EMPLOYER, WORKER, NEIGHBOUR = 999, 200, 100, 101


@pytest.fixture
async def telegram_api(harness):
    services = harness.services
    app = create_app(services, notifier=TelegramNotifier(harness.bot, services), bot_username="smena_test_bot")
    client = await ApiClient.start(services, app=app)
    yield client, harness
    await client.close()


async def test_booking_flow_notifies_employer_and_worker(telegram_api, clock):
    api, harness = telegram_api
    services = harness.services
    await make_employer(services, user_id=EMPLOYER)
    await make_worker(services, user_id=WORKER)
    shift = await make_shift(services)
    worker = await api.login(WORKER)
    employer = await api.login(EMPLOYER)
    _, body, _ = await api.post(f"/api/v1/shifts/{shift.id}/bookings", token=worker)
    booking_id = body["data"]["id"]
    assert "записался Иван Петров" in harness.last_text(EMPLOYER)
    clock.set(shift.starts_at)
    await api.post(f"/api/v1/bookings/{booking_id}/check-in", {"lat": SIMF[0], "lon": SIMF[1]}, token=worker)
    assert "отметился на смене" in harness.last_text(EMPLOYER)
    clock.set(shift.ends_at)
    await api.post(f"/api/v1/bookings/{booking_id}/check-out", token=worker)
    assert harness.button_data(EMPLOYER, "✅ Подтвердить смену")
    await api.post(f"/api/v1/bookings/{booking_id}/confirm", token=employer)
    assert "Работодатель подтвердил смену" in harness.last_text(WORKER)


async def test_new_shift_is_broadcast_to_city_workers(telegram_api):
    api, harness = telegram_api
    services = harness.services
    await make_employer(services, user_id=EMPLOYER)
    await make_worker(services, user_id=NEIGHBOUR)
    start = services.clock.now() + timedelta(days=1)
    form = {"title": "Официант на банкет", "category": "food", "city": "Симферополь", "address": "ул. Пушкина, 5",
            "lat": SIMF[0], "lon": SIMF[1], "starts_at": start.isoformat(),
            "ends_at": (start + timedelta(hours=6)).isoformat(), "pay": 3000, "slots": 3}
    status, _, _ = await api.post("/api/v1/shifts", form, token=await api.login(EMPLOYER))
    assert status == 201
    assert "Новая смена в вашем городе" in harness.last_text(NEIGHBOUR)


async def test_employer_registration_reaches_admin(telegram_api):
    api, harness = telegram_api
    token = await api.login(EMPLOYER)
    form = {"role": "employer", "consent": True, "company_name": "ООО Ромашка", "contact_name": "Анна Смирнова",
            "phone": "+79787654321", "city": "Ялта", "inn": "7707083893"}
    status, _, _ = await api.post("/api/v1/me/registration", form, token=token)
    assert status == 201
    assert "Новая компания на проверку" in harness.last_text(ADMIN)
    await api.post(f"/api/v1/admin/employers/{EMPLOYER}/verify", token=await api.login(ADMIN))
    assert "Компания проверена" in harness.last_text(EMPLOYER)
