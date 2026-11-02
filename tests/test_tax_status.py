"""Исполнители — только самозанятые или ИП: проверка в ФНС, подсказки, запрет записи, фоновые проверки."""
from datetime import timedelta

import pytest

from smena_bot.bot.scheduler import Scheduler
from smena_bot.services.errors import PermissionDeniedError
from smena_bot.services.tax import TaxStatusRequired
from tests.factories import PERSON_INN, make_employer, make_shift, make_worker

USER = 4242
WORKER_FORM = {"role": "worker", "consent": True, "full_name": "Иван Петров", "birth_date": "2001-03-05",
               "phone": "+79781234567", "city": "Ялта", "inn": PERSON_INN}


def npd(services):
    return services.tax.npd


async def test_self_employed_is_confirmed(services):
    user = await make_worker(services)
    assert (user.tax_status, user.tax_form, user.can_book) == ("confirmed", "npd", True)
    assert user.tax_checked_at == services.clock.now()


async def test_ip_is_confirmed_via_egrip(services):
    npd(services).unregistered.add(PERSON_INN)
    user = await make_worker(services)
    assert (user.tax_status, user.tax_form) == ("confirmed", "ip") and len(user.tax_ogrnip) == 15


async def test_not_registered_cannot_book(services):
    npd(services).unregistered.add(PERSON_INN)
    services.tax.registry.missing.add(PERSON_INN)
    await make_employer(services)
    user = await make_worker(services)
    assert user.tax_status == "not_registered" and not user.can_book
    shift = await make_shift(services)
    with pytest.raises(TaxStatusRequired, match="Мой налог"):
        await services.bookings.book(user.id, shift.id)


async def test_inactive_ip_is_not_enough(services):
    npd(services).unregistered.add(PERSON_INN)
    services.tax.registry.statuses[PERSON_INN] = "liquidated"
    assert (await make_worker(services)).tax_status == "not_registered"


async def test_fns_failure_and_busy(services):
    npd(services).failing = True
    services.tax.registry.missing.add(PERSON_INN)
    assert (await make_worker(services)).tax_status == "error"
    npd(services).failing, npd(services).busy = False, True
    assert (await services.tax.check(100)).tax_status == "pending"


async def test_confirmed_status_survives_fns_outage(services):
    await make_worker(services)
    npd(services).failing = True
    services.tax.registry.missing.add(PERSON_INN)
    assert (await services.tax.check(100)).tax_status == "confirmed"
    npd(services).failing, npd(services).busy = False, True
    assert (await services.tax.check(100)).tax_status == "confirmed"


async def test_lost_status_blocks_booking(services):
    await make_worker(services)
    npd(services).unregistered.add(PERSON_INN)
    services.tax.registry.missing.add(PERSON_INN)
    assert (await services.tax.check(100)).tax_status == "not_registered"


async def test_background_queue(services):
    npd(services).busy = True
    await make_worker(services, user_id=100)
    await make_worker(services, user_id=101)
    assert await services.tax.due(10) == [100, 101]
    npd(services).busy = False
    changed = await services.tax.process_due(limit=1)
    assert [(u.id, u.tax_status, before) for u, before in changed] == [(100, "confirmed", "pending")]
    assert await services.tax.due(10) == [101]
    await services.tax.process_due()
    assert await services.tax.due(10) == []
    # ежемесячная перепроверка подтверждённых
    services.clock.advance(timedelta(days=31))
    assert set(await services.tax.due(10)) == {100, 101}


async def test_error_is_retried_after_pause(services):
    npd(services).failing = True
    services.tax.registry.missing.add(PERSON_INN)
    await make_worker(services)
    assert await services.tax.due(10) == []
    services.clock.advance(timedelta(minutes=11))
    assert await services.tax.due(10) == [100]


async def test_set_inn_only_until_confirmed(services):
    await make_worker(services)
    with pytest.raises(PermissionDeniedError):
        await services.tax.set_inn(100, "7707083893")
    npd(services).unregistered.add(PERSON_INN)
    services.tax.registry.missing.add(PERSON_INN)
    await make_worker(services, user_id=101)
    user = await services.tax.set_inn(101, "526317984689")
    assert (user.inn, user.tax_status) == ("526317984689", "pending")
    assert (await services.tax.check(101)).tax_status == "confirmed"


async def test_api_registration_reports_status(api):
    services = api.context.services
    npd(services).unregistered.add(PERSON_INN)
    services.tax.registry.missing.add(PERSON_INN)
    token = await api.login(USER)
    status, body, _ = await api.post("/api/v1/me/registration", WORKER_FORM, token=token)
    assert status == 201
    tax = body["data"]["profile"]["tax"]
    assert (tax["status"], tax["can_book"], tax["form"]) == ("not_registered", False, None)
    assert "Мой налог" in tax["message"] and tax["my_tax_url"].startswith("https://")
    # книжка закрыта с понятным кодом ошибки
    await make_employer(services)
    shift = await make_shift(services)
    status, body, _ = await api.post(f"/api/v1/shifts/{shift.id}/bookings", token=token)
    assert status == 403 and body["error"]["code"] == "tax_status_required"
    # оформил самозанятость — проверяет снова; частые повторы не ходят в ФНС
    npd(services).unregistered.clear()
    calls = len(npd(services).calls)
    status, body, _ = await api.post("/api/v1/me/tax-check", token=token)
    assert body["data"]["profile"]["tax"]["status"] == "not_registered" and len(npd(services).calls) == calls
    services.clock.advance(timedelta(minutes=2))
    status, body, _ = await api.post("/api/v1/me/tax-check", token=token)
    tax = body["data"]["profile"]["tax"]
    assert status == 200 and (tax["status"], tax["can_book"], tax["form"]) == ("confirmed", True, "npd")


async def test_api_tax_check_can_fix_inn(api):
    services = api.context.services
    npd(services).unregistered.add(PERSON_INN)
    services.tax.registry.missing.add(PERSON_INN)
    token = await api.login(USER)
    await api.post("/api/v1/me/registration", WORKER_FORM, token=token)
    status, body, _ = await api.post("/api/v1/me/tax-check", {"inn": "123"}, token=token)
    assert status == 422 and body["error"]["details"][0]["field"] == "inn"
    status, body, _ = await api.post("/api/v1/me/tax-check", {"inn": "526317984689"}, token=token)
    assert body["data"]["profile"]["tax"]["status"] == "confirmed"
    assert body["data"]["profile"]["inn_masked"].endswith("4689")


async def test_employer_cannot_tax_check(api):
    await make_employer(api.context.services, user_id=USER)
    status, _, _ = await api.post("/api/v1/me/tax-check", token=await api.login(USER))
    assert status == 403


async def test_scheduler_checks_and_notifies(harness):
    services = harness.services
    npd(services).busy = True
    await make_worker(services)
    npd(services).busy = False
    report = await Scheduler(harness.bot, services, interval_s=0.01).tick()
    assert report["tax_checked"] == 1
    assert "Статус подтверждён" in harness.last_text(100)
    assert (await services.users.get(100)).can_book


async def test_meta_describes_tax_and_company(api):
    _, body, _ = await api.get("/api/v1/meta")
    data = body["data"]
    assert data["tax"]["my_tax_url"] and "Мой налог" in data["tax"]["how_to_register"]
    assert data["company"]["lookup_enabled"] is True
    bases = {b["code"]: b["forms"] for b in data["company"]["signatory_bases"]}
    assert bases == {"charter": ["ooo"], "power_of_attorney": ["ooo", "ip"], "egrip": ["ip"]}
