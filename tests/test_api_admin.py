"""Администрирование через API."""
from datetime import timedelta

import pytest

from tests.factories import COMPANY_INN, make_employer, make_shift, make_worker

ADMIN, EMPLOYER, PENDING, WORKER = 999, 200, 300, 100


@pytest.fixture
async def world(api):
    services = api.context.services
    await make_employer(services, user_id=EMPLOYER)
    await make_employer(services, user_id=PENDING, verified=False, company_name="ИП Новиков")
    await make_worker(services, user_id=WORKER)
    tokens = {uid: await api.login(uid) for uid in (ADMIN, EMPLOYER, WORKER)}
    return api, services, tokens


async def test_admin_endpoints_require_admin(world):
    api, _, tokens = world
    for path in ("/api/v1/admin/stats", "/api/v1/admin/employers", "/api/v1/admin/payouts"):
        status, body, _ = await api.get(path, token=tokens[WORKER])
        assert status == 403 and body["error"]["code"] == "forbidden", path
        status, _, _ = await api.get(path)
        assert status == 401, path
    status, _, _ = await api.post(f"/api/v1/admin/employers/{PENDING}/verify", token=tokens[EMPLOYER])
    assert status == 403


async def test_verify_and_reject_employers(world):
    api, services, tokens = world
    _, body, _ = await api.get("/api/v1/admin/employers", token=tokens[ADMIN])
    assert [(u["id"], u["company_name"], u["inn"]) for u in body["data"]] == [(PENDING, "ИП Новиков", COMPANY_INN)]
    status, body, _ = await api.post(f"/api/v1/admin/employers/{PENDING}/verify", token=tokens[ADMIN])
    assert status == 200 and body["data"]["verified"] is True
    assert api.notifier.events[-1][0] == "employer_reviewed" and api.notifier.events[-1][1][1] is True
    await make_employer(services, user_id=301, verified=False)
    status, body, _ = await api.post("/api/v1/admin/employers/301/reject", token=tokens[ADMIN])
    assert status == 200 and body["data"]["blocked"] is True
    status, body, _ = await api.post(f"/api/v1/admin/employers/{WORKER}/verify", token=tokens[ADMIN])
    assert status == 422
    status, _, _ = await api.post("/api/v1/admin/employers/123456/verify", token=tokens[ADMIN])
    assert status == 404


async def test_block_and_unblock(world):
    api, services, tokens = world
    await services.users.add_strike(WORKER)
    status, body, _ = await api.post(f"/api/v1/admin/users/{WORKER}/block", token=tokens[ADMIN])
    assert status == 200 and body["data"]["blocked"] is True
    status, body, _ = await api.post(f"/api/v1/admin/users/{WORKER}/unblock", token=tokens[ADMIN])
    assert body["data"]["blocked"] is False and body["data"]["strikes"] == 0
    status, _, _ = await api.post(f"/api/v1/admin/users/{ADMIN}/block", token=tokens[ADMIN])
    assert status == 422


async def test_payouts_and_stats(world, clock):
    api, services, tokens = world
    shift = await make_shift(services, employer_id=EMPLOYER, pay=4000)
    booking = await services.bookings.book(WORKER, shift.id)
    clock.set(shift.starts_at)
    await services.attendance.check_in_by_code(WORKER, booking.id, shift.checkin_code)
    await services.attendance.confirm(EMPLOYER, booking.id)
    await services.users.set_payout_bank(WORKER, "Т-Банк")
    status, body, _ = await api.get("/api/v1/admin/payouts", token=tokens[ADMIN])
    assert status == 200 and body["meta"] == {"count": 1, "total": 4000}
    payout = body["data"][0]
    assert payout["worker"]["bank"] == "Т-Банк" and payout["worker"]["phone"] == "+79781234567"
    status, body, _ = await api.post(f"/api/v1/admin/payouts/{payout['id']}/mark-paid", token=tokens[ADMIN])
    assert status == 200 and body["data"]["status"] == "paid"
    assert api.notifier.names()[-1] == "payout_paid"
    status, _, _ = await api.post(f"/api/v1/admin/payouts/{payout['id']}/mark-paid", token=tokens[ADMIN])
    assert status == 409
    clock.set(shift.starts_at + timedelta(days=1))
    status, body, _ = await api.get("/api/v1/admin/stats", token=tokens[ADMIN])
    stats = body["data"]
    assert stats["workers"] == 1 and stats["employers"] == 1 and stats["employers_pending"] == 1
    assert stats["bookings_30d"] == {"completed": 1} and stats["fill_rate"] == 100.0
    assert stats["payouts_paid_30d"] == 4000 and stats["workers_by_region"] == {"Крым": 1}
    status, _, _ = await api.get("/api/v1/admin/payouts?status=paid", token=tokens[ADMIN])
    assert status == 400
