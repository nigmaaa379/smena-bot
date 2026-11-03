"""Безопасная сделка через REST API: оплата смены, вебхук, статусы денег, споры, решение админа."""
from datetime import timedelta

import pytest

from tests.conftest import NOW
from tests.escrow_helpers import ADMIN, funded_shift
from tests import escrow_helpers
from tests.factories import SIMF, make_employer, make_worker

# фикстуры безопасной сделки (FakeProvider) вместо общих из conftest
provider, services, settings = escrow_helpers.provider, escrow_helpers.services, escrow_helpers.settings

EMPLOYER, WORKER, OTHER_EMPLOYER = 200, 100, 201
START = NOW + timedelta(days=1)
SHIFT_FORM = {
    "title": "Сборщик заказов", "category": "warehouse", "city": "Симферополь", "address": "ул. Киевская, 1",
    "lat": SIMF[0], "lon": SIMF[1], "starts_at": "2027-06-02T09:00:00+03:00", "ends_at": "2027-06-02T17:00:00+03:00",
    "pay": 3000, "slots": 2,
}


@pytest.fixture
async def world(api):
    services = api.context.services
    await make_employer(services, user_id=EMPLOYER)
    await make_employer(services, user_id=OTHER_EMPLOYER, inn="7728168971")
    await make_worker(services, user_id=WORKER)
    await services.users.set_payout_bank(WORKER, "Сбербанк")
    tokens = {uid: await api.login(uid) for uid in (EMPLOYER, OTHER_EMPLOYER, WORKER, ADMIN)}
    return api, services, tokens


async def test_meta_describes_escrow(world):
    api, _, _ = world
    _, body, _ = await api.get("/api/v1/meta")
    escrow = body["data"]["escrow"]
    assert escrow["enabled"] and escrow["required"] and escrow["auto_release_h"] == 24
    codes = {r["code"] for r in body["data"]["dispute_reasons"]["employer"]}
    assert codes == {"not_worked", "poor_quality", "other"}


async def test_publish_then_pay_then_visible(world, provider):
    api, services, tokens = world
    status, body, _ = await api.post("/api/v1/shifts", SHIFT_FORM, token=tokens[EMPLOYER])
    assert status == 201, body
    shift = body["data"]
    assert shift["funded"] is False and shift["funding"]["status"] == "unfunded"
    assert shift["funding"]["total"] == 6000
    assert "shift_published" not in api.notifier.names()  # рассылка — только после оплаты
    _, body, _ = await api.get("/api/v1/shifts?city=Симферополь", token=tokens[WORKER])
    assert body["data"] == []
    status, _, _ = await api.post(f"/api/v1/shifts/{shift['id']}/bookings", token=tokens[WORKER])
    assert status == 409
    for uid, expected in ((WORKER, 403), (OTHER_EMPLOYER, 404)):
        status, _, _ = await api.post(f"/api/v1/shifts/{shift['id']}/funding", token=tokens[uid])
        assert status == expected
    status, body, _ = await api.post(f"/api/v1/shifts/{shift['id']}/funding", token=tokens[EMPLOYER])
    assert status == 201 and body["data"]["status"] == "pending"
    url = body["data"]["confirmation_url"]
    assert url.startswith("https://pay.example.test/")
    _, body, _ = await api.get(f"/api/v1/shifts/{shift['id']}/funding", token=tokens[EMPLOYER])
    assert body["data"]["status"] == "pending" and body["data"]["confirmation_url"] == url
    provider.complete(url.rsplit("/", 1)[1])
    _, body, _ = await api.get(f"/api/v1/shifts/{shift['id']}/funding", token=tokens[EMPLOYER])
    assert body["data"]["status"] == "funded" and body["data"]["shift"]["funded"] is True
    assert api.notifier.names().count("shift_funded") == 1
    _, body, _ = await api.get("/api/v1/shifts?city=Симферополь", token=tokens[WORKER])
    assert [s["id"] for s in body["data"]] == [shift["id"]] and body["data"][0]["funded"] is True
    assert "funding" not in body["data"][0]  # сумма депозита — только владельцу
    _, body, _ = await api.get("/api/v1/me/shifts", token=tokens[EMPLOYER])
    assert body["data"][0]["funding"]["status"] == "funded"


async def test_webhook_confirms_payment(world, provider):
    api, services, tokens = world
    _, body, _ = await api.post("/api/v1/shifts", SHIFT_FORM, token=tokens[EMPLOYER])
    shift_id = body["data"]["id"]
    _, body, _ = await api.post(f"/api/v1/shifts/{shift_id}/funding", token=tokens[EMPLOYER])
    payment_id = body["data"]["confirmation_url"].rsplit("/", 1)[1]
    # Поддельное уведомление «оплачено» не помогает: статус перепроверяется у провайдера.
    status, _, _ = await api.post("/api/v1/payments/webhook", {"event": "payment.succeeded", "object": {"id": payment_id}})
    assert status == 200 and not (await services.shifts.require(shift_id)).funded
    provider.complete(payment_id)
    status, _, _ = await api.post("/api/v1/payments/webhook", {"event": "payment.succeeded", "object": {"id": payment_id}})
    assert status == 200 and (await services.shifts.require(shift_id)).funded
    assert api.notifier.names().count("shift_funded") == 1
    for junk in ({}, {"event": 1}, {"event": "payment.succeeded", "object": "x"}):
        status, _, _ = await api.post("/api/v1/payments/webhook", junk)
        assert status == 200
    status, _, _ = await api.request("POST", "/api/v1/payments/webhook", data=b"not json")
    assert status == 200


async def _work(api, services, clock, tokens, provider):
    shift = await funded_shift(services, provider, start=START, pay=3000, slots=2)
    _, body, _ = await api.post(f"/api/v1/shifts/{shift.id}/bookings", token=tokens[WORKER])
    booking = body["data"]
    assert booking["escrow"]["status"] == "held" and booking["can_dispute"] is False
    assert booking["shift"]["funded"] is True and booking["dispute"] is None
    clock.set(START)
    status, body, _ = await api.post(f"/api/v1/bookings/{booking['id']}/check-in",
                                     {"lat": SIMF[0], "lon": SIMF[1]}, token=tokens[WORKER])
    assert status == 200, body
    return shift, booking["id"]


async def test_confirm_pays_worker_automatically(world, clock, provider):
    api, services, tokens = world
    shift, booking_id = await _work(api, services, clock, tokens, provider)
    _, body, _ = await api.get("/api/v1/me/earnings", token=tokens[WORKER])
    assert body["data"]["guaranteed"] == 3000
    _, body, _ = await api.get(f"/api/v1/shifts/{shift.id}/bookings", token=tokens[EMPLOYER])
    assert body["data"][0]["escrow"]["status"] == "held" and body["data"][0]["can_dispute"] is True
    status, body, _ = await api.post(f"/api/v1/bookings/{booking_id}/confirm", token=tokens[EMPLOYER])
    assert status == 200
    assert "payout_paid" in api.notifier.names()
    _, body, _ = await api.get("/api/v1/me/bookings?scope=all", token=tokens[WORKER])
    assert body["data"][0]["escrow"]["status"] == "paid"
    _, body, _ = await api.get("/api/v1/me/earnings", token=tokens[WORKER])
    assert body["data"]["paid"] == 3000 and body["data"]["guaranteed"] == 0


async def test_dispute_flow(world, clock, provider):
    api, services, tokens = world
    shift, booking_id = await _work(api, services, clock, tokens, provider)
    status, body, _ = await api.post(f"/api/v1/bookings/{booking_id}/dispute",
                                     {"reason": "not_worked", "comment": "Ушёл"}, token=tokens[EMPLOYER])
    assert status == 422  # комментарий короче 10 символов
    status, body, _ = await api.post(f"/api/v1/bookings/{booking_id}/dispute",
                                     {"reason": "not_worked", "comment": "Ушёл через час после начала"},
                                     token=tokens[OTHER_EMPLOYER])
    assert status == 404
    status, body, _ = await api.post(f"/api/v1/bookings/{booking_id}/dispute",
                                     {"reason": "not_worked", "comment": "Ушёл через час после начала"},
                                     token=tokens[EMPLOYER])
    assert status == 201, body
    assert body["data"]["dispute"]["reason_title"].startswith("Исполнитель не работал")
    assert body["data"]["escrow"]["status"] == "disputed"
    assert "dispute_opened" in api.notifier.names()
    status, body, _ = await api.post(f"/api/v1/bookings/{booking_id}/confirm", token=tokens[EMPLOYER])
    assert status == 409
    _, body, _ = await api.get("/api/v1/me/bookings", token=tokens[WORKER])
    assert body["data"][0]["dispute"]["opened_by"] == "employer" and body["data"][0]["escrow"]["status"] == "disputed"
    status, _, _ = await api.get("/api/v1/admin/disputes", token=tokens[EMPLOYER])
    assert status == 403
    _, body, _ = await api.get("/api/v1/admin/disputes", token=tokens[ADMIN])
    [item] = body["data"]
    assert body["meta"]["open"] == 1 and item["worker"]["name"] == "Иван Петров"
    assert item["employer"]["name"] == "ООО Ромашка" and item["shift"]["pay"] == 3000
    _, body, _ = await api.get("/api/v1/admin/stats", token=tokens[ADMIN])
    assert body["data"]["disputes_open"] == 1
    status, body, _ = await api.post(f"/api/v1/admin/disputes/{item['id']}/resolve", {"worker_amount": 5000, "comment": ""},
                                     token=tokens[ADMIN])
    assert status == 422
    status, body, _ = await api.post(f"/api/v1/admin/disputes/{item['id']}/resolve",
                                     {"worker_amount": 1500, "comment": "Отработал половину"}, token=tokens[ADMIN])
    assert status == 200 and body["data"]["resolution"] == "split" and body["data"]["status"] == "resolved"
    assert {"dispute_resolved", "payout_paid"} <= set(api.notifier.names())
    _, body, _ = await api.get("/api/v1/me/earnings", token=tokens[WORKER])
    assert body["data"]["paid"] == 1500
    _, body, _ = await api.get("/api/v1/admin/disputes?status=resolved", token=tokens[ADMIN])
    assert len(body["data"]) == 1
    status, _, _ = await api.get("/api/v1/admin/disputes?status=weird", token=tokens[ADMIN])
    assert status == 400


async def test_cancel_funded_shift_refunds(world, provider):
    api, services, tokens = world
    shift = await funded_shift(services, provider, start=START, pay=2000, slots=1)
    status, body, _ = await api.post(f"/api/v1/shifts/{shift.id}/cancel", token=tokens[EMPLOYER])
    assert status == 200
    assert provider.refunds and provider.refunds[0][1] == 2000
    _, body, _ = await api.get(f"/api/v1/shifts/{shift.id}", token=tokens[EMPLOYER])
    assert body["data"]["funding"]["status"] == "settled" and body["data"]["funding"]["refunded_amount"] == 2000
