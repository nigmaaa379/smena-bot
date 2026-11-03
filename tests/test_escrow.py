"""Безопасная сделка на уровне сервисов: оплата смены, резерв, выплата, споры, возврат остатка."""
from dataclasses import replace
from datetime import timedelta

import pytest

from smena_bot.config import Settings
from smena_bot.services.container import Services
from smena_bot.services.errors import ConflictError, DomainError, NotFoundError, PermissionDeniedError
from smena_bot.services.payments import FakeProvider
from tests.conftest import NOW
from tests.escrow_helpers import ADMIN, funded_shift
from tests import escrow_helpers
from tests.factories import SIMF, make_employer, make_shift, make_worker

# фикстуры безопасной сделки (FakeProvider) вместо общих из conftest
provider, services, settings = escrow_helpers.provider, escrow_helpers.services, escrow_helpers.settings

EMPLOYER, WORKER, OTHER = 200, 100, 101
START = NOW + timedelta(days=1)


@pytest.fixture
async def world(services):
    await make_employer(services, user_id=EMPLOYER)
    await make_worker(services, user_id=WORKER)
    await make_worker(services, user_id=OTHER)
    await services.users.set_payout_bank(WORKER, "Сбербанк")


async def worked(services, clock, provider, *, pay=3000, slots=2, checkout=True):
    shift = await funded_shift(services, provider, start=START, pay=pay, slots=slots)
    booking = await services.bookings.book(WORKER, shift.id)
    clock.set(START)
    await services.attendance.check_in_by_location(WORKER, booking.id, *SIMF)
    if checkout:
        clock.set(START + timedelta(hours=8))
        await services.attendance.check_out(WORKER, booking.id)
    return shift, await services.bookings.require(booking.id)


async def state(services, booking_id):
    booking = await services.bookings.require(booking_id)
    return await services.escrow.booking_escrow(booking, await services.shifts.require(booking.shift_id))


async def test_unfunded_shift_is_hidden_until_paid(services, provider, world):
    shift = await make_shift(services, start=START, pay=2500, slots=2)
    assert await services.shifts.list_open("Симферополь") == []
    with pytest.raises(ConflictError, match="не оплатил"):
        await services.bookings.book(WORKER, shift.id)
    funding, funded = await services.escrow.start_funding(EMPLOYER, shift.id)
    assert not funded and funding.status == "pending"
    assert (funding.quote.amount, funding.quote.fee, funding.quote.total) == (5000, 0, 5000)
    assert funding.deposit.confirmation_url.startswith("https://")
    again, _ = await services.escrow.start_funding(EMPLOYER, shift.id)  # повтор — та же оплата
    assert again.deposit.id == funding.deposit.id and len(provider.payments) == 1
    provider.complete(funding.deposit.provider_payment_id)
    funding, funded = await services.escrow.refresh_funding(EMPLOYER, shift.id)
    assert funded and funding.status == "funded" and funding.deposit.confirmation_url is None
    _, again_funded = await services.escrow.refresh_funding(EMPLOYER, shift.id)
    assert again_funded is False  # «опубликовано» сообщаем один раз
    assert [s.id for s in await services.shifts.list_open("Симферополь")] == [shift.id]
    await services.bookings.book(WORKER, shift.id)
    with pytest.raises(ConflictError, match="уже оплачена"):
        await services.escrow.start_funding(EMPLOYER, shift.id)


async def test_cancelled_payment_allows_new_attempt(services, provider, world):
    shift = await make_shift(services, start=START)
    funding, _ = await services.escrow.start_funding(EMPLOYER, shift.id)
    provider.complete(funding.deposit.provider_payment_id, succeeded=False)
    funding, _ = await services.escrow.refresh_funding(EMPLOYER, shift.id)
    assert funding.status == "unfunded" and funding.deposit.status == "cancelled"
    retry, _ = await services.escrow.start_funding(EMPLOYER, shift.id)
    assert retry.status == "pending" and retry.deposit.id != funding.deposit.id


async def test_funding_rules(services, provider, world, clock):
    shift = await make_shift(services, start=START)
    with pytest.raises(NotFoundError):
        await services.escrow.start_funding(OTHER, shift.id)
    await services.bookings.cancel_shift(EMPLOYER, shift.id)
    with pytest.raises(ConflictError, match="отменена"):
        await services.escrow.start_funding(EMPLOYER, shift.id)
    late = await make_shift(services, start=NOW + timedelta(hours=2))
    clock.set(NOW + timedelta(hours=3))
    with pytest.raises(ConflictError, match="началась"):
        await services.escrow.start_funding(EMPLOYER, late.id)


async def test_fee_is_added_on_top(db, clock, world, services, provider):
    fee_services = Services.build(db, clock, replace(services.settings, escrow_fee_pct=7), provider=provider)
    shift = await make_shift(fee_services, start=START, pay=2500, slots=3)
    quote = await fee_services.escrow.quote(shift)
    assert (quote.amount, quote.fee, quote.total) == (7500, 525, 8025)


async def test_auto_succeed_provider_funds_immediately(db, clock, settings):
    services = Services.build(db, clock, settings, provider=FakeProvider(auto_succeed=True))
    await make_employer(services, user_id=EMPLOYER)
    shift = await make_shift(services, start=START)
    funding, funded = await services.escrow.start_funding(EMPLOYER, shift.id)
    assert funded and funding.status == "funded"


async def test_confirm_releases_and_pays_out(services, provider, world, clock):
    shift, booking = await worked(services, clock, provider)
    held = await state(services, booking.id)
    assert held.status == "held" and held.amount == 3000 and held.release_at == shift.ends_at + timedelta(hours=24)
    assert await services.escrow.guaranteed_for_worker(WORKER) == 3000
    await services.attendance.confirm(EMPLOYER, booking.id)
    assert (await state(services, booking.id)).status == "released"
    paid = await services.escrow.execute_payouts()
    assert len(paid) == 1
    assert provider.payout_requests == [{"amount": 3000, "phone": "+79781234567", "bank": "Сбербанк",
                                         "deal_id": f"fake-deal-{(await services.escrow.deposit_for(shift.id)).provider_payment_id}"}]
    final = await state(services, booking.id)
    assert final.status == "paid" and final.payout_status == "paid"
    assert await services.escrow.execute_payouts() == []  # повторно не платим
    assert (await services.payouts.earnings(WORKER)).paid == 3000


async def test_payout_needs_bank_and_retries(services, provider, world, clock):
    await services.db.execute("UPDATE users SET payout_bank = NULL WHERE id = ?", (WORKER,))
    await services.db.execute("UPDATE payment_methods SET status = 'removed' WHERE user_id = ?", (WORKER,))
    _, booking = await worked(services, clock, provider)
    await services.attendance.confirm(EMPLOYER, booking.id)
    assert await services.escrow.execute_payouts() == []
    assert "банк" in (await state(services, booking.id)).payout_error
    await services.users.set_payout_bank(WORKER, "Т-Банк")
    provider.fail_payouts = True
    for _ in range(services.settings.payout_max_attempts + 2):
        assert await services.escrow.execute_payouts() == []
    row = await services.db.fetchone("SELECT * FROM payouts WHERE booking_id = ?", (booking.id,))
    assert row["payout_attempts"] == services.settings.payout_max_attempts and row["status"] == "pending"
    assert len(provider.payout_requests) == services.settings.payout_max_attempts
    view = await services.payouts.mark_paid(ADMIN, row["id"])  # дальше — вручную администратором
    assert view.payout.status == "paid"


async def test_auto_release_after_silence(services, provider, world, clock):
    shift, booking = await worked(services, clock, provider)
    clock.set(shift.ends_at + timedelta(hours=24))
    assert [r.booking.id for r in await services.attendance.auto_confirm()] == [booking.id]
    assert (await state(services, booking.id)).status == "released"


async def test_employer_dispute_freezes_money_then_split(services, provider, world, clock):
    shift, booking = await worked(services, clock, provider, pay=3000, slots=2)
    assert await services.escrow.can_dispute(booking, shift, "employer")
    view = await services.escrow.open_dispute(EMPLOYER, booking.id, "not_worked", "Ушёл через два часа после начала")
    assert view.dispute.opened_role == "employer" and view.dispute.status == "open"
    assert (await state(services, booking.id)).status == "disputed"
    assert await services.escrow.guaranteed_for_worker(WORKER) == 0
    with pytest.raises(ConflictError, match="спор"):
        await services.attendance.confirm(EMPLOYER, booking.id)
    clock.set(shift.ends_at + timedelta(hours=30))
    assert await services.attendance.auto_confirm() == []  # спор не автоподтверждается
    assert await services.shifts.close_finished() == 0
    with pytest.raises(ConflictError, match="уже открыт"):
        await services.escrow.open_dispute(WORKER, booking.id, "other", "Я отработал всю смену полностью")
    with pytest.raises(PermissionDeniedError):
        await services.escrow.resolve_dispute(WORKER, view.dispute.id, 1500, "")
    with pytest.raises(DomainError, match="от 0 до 3000"):
        await services.escrow.resolve_dispute(ADMIN, view.dispute.id, 3001, "")
    resolved = await services.escrow.resolve_dispute(ADMIN, view.dispute.id, 1000, "Отработал 3 часа из 8")
    assert resolved.dispute.resolution == "split" and resolved.booking.status == "completed"
    assert (await state(services, booking.id)).amount == 1000
    with pytest.raises(ConflictError, match="решён"):
        await services.escrow.resolve_dispute(ADMIN, view.dispute.id, 0, "")
    assert len(await services.escrow.execute_payouts()) == 1
    # Закрытие смены и расчёт: работодателю возвращается всё, кроме 1000 ₽.
    assert await services.shifts.close_finished() == 1
    assert await services.escrow.settle_finished() == []  # ещё идёт срок споров исполнителей
    clock.set(shift.ends_at + timedelta(hours=72))
    [deposit] = await services.escrow.settle_finished()
    assert deposit.status == "settled" and deposit.refunded_amount == 6000 - 1000
    assert provider.refunds == [(deposit.provider_payment_id, 5000)]
    assert await services.escrow.settle_finished() == []


async def test_dispute_for_employer_full_refund(services, provider, world, clock):
    shift, booking = await worked(services, clock, provider, slots=1)
    view = await services.escrow.open_dispute(EMPLOYER, booking.id, "poor_quality", "Работа не выполнена совсем")
    resolved = await services.escrow.resolve_dispute(ADMIN, view.dispute.id, 0, "Подтверждено фото")
    assert resolved.dispute.resolution == "employer"
    assert (await state(services, booking.id)).status == "refunded"
    clock.set(shift.ends_at + timedelta(hours=72))
    await services.shifts.close_finished()
    [deposit] = await services.escrow.settle_finished()
    assert deposit.refunded_amount == 3000


async def test_worker_contests_no_show(services, provider, world, clock):
    shift = await funded_shift(services, provider, start=START, pay=2800, slots=1)
    booking = await services.bookings.book(WORKER, shift.id)
    clock.set(START + timedelta(minutes=61))
    await services.attendance.auto_no_shows()
    assert (await services.users.get(WORKER)).strikes == 1
    assert (await state(services, booking.id)).status == "returned"
    assert not await services.escrow.can_dispute(await services.bookings.require(booking.id), shift, "employer")
    view = await services.escrow.open_dispute(WORKER, booking.id, "wrong_no_show", "Был на месте, геопозиция не работала")
    resolved = await services.escrow.resolve_dispute(ADMIN, view.dispute.id, 2800, "Работодатель подтвердил")
    assert resolved.dispute.resolution == "worker" and resolved.booking.status == "completed"
    assert (await services.users.get(WORKER)).strikes == 0  # штраф снят
    assert (await state(services, booking.id)).status == "released"


async def test_dispute_validation(services, provider, world, clock):
    shift = await funded_shift(services, provider, start=START)
    booking = await services.bookings.book(WORKER, shift.id)
    with pytest.raises(ConflictError, match="нельзя"):  # ещё не отметился
        await services.escrow.open_dispute(WORKER, booking.id, "other", "Длинный комментарий к спору")
    clock.set(START)
    await services.attendance.check_in_by_location(WORKER, booking.id, *SIMF)
    with pytest.raises(NotFoundError):
        await services.escrow.open_dispute(OTHER, booking.id, "other", "Длинный комментарий к спору")
    with pytest.raises(DomainError, match="причину"):
        await services.escrow.open_dispute(WORKER, booking.id, "not_worked", "Длинный комментарий к спору")
    with pytest.raises(DomainError, match="от 10"):
        await services.escrow.open_dispute(WORKER, booking.id, "other", "коротко")
    clock.set(shift.ends_at + timedelta(hours=24))
    with pytest.raises(DomainError, match="истёк"):  # работодатель — только до автоподтверждения
        await services.escrow.open_dispute(EMPLOYER, booking.id, "not_worked", "Длинный комментарий к спору")
    await services.escrow.open_dispute(WORKER, booking.id, "not_confirmed", "Работодатель не подтверждает смену")


async def test_cancelled_shift_is_refunded_with_fee(db, clock, world, services, provider):
    fee_services = Services.build(db, clock, replace(services.settings, escrow_fee_pct=10), provider=provider)
    shift = await funded_shift(fee_services, provider, start=START, pay=2000, slots=2)
    await fee_services.bookings.book(WORKER, shift.id)
    await fee_services.bookings.cancel_shift(EMPLOYER, shift.id)
    [deposit] = await fee_services.escrow.settle_finished()
    assert deposit.refunded_amount == 4000 + 400


async def test_unused_slots_are_returned(services, provider, world, clock):
    shift, booking = await worked(services, clock, provider, pay=3000, slots=3)
    await services.attendance.confirm(EMPLOYER, booking.id)
    clock.set(shift.ends_at + timedelta(hours=72))
    await services.shifts.close_finished()
    [deposit] = await services.escrow.settle_finished()
    assert deposit.refunded_amount == 9000 - 3000


async def test_sync_pending_funds_or_cancels(services, provider, world, clock):
    paid = await make_shift(services, start=START, title="Оплаченная")
    dropped = await make_shift(services, start=START, title="Отменённая")
    f1, _ = await services.escrow.start_funding(EMPLOYER, paid.id)
    f2, _ = await services.escrow.start_funding(EMPLOYER, dropped.id)
    provider.complete(f1.deposit.provider_payment_id)
    await services.bookings.cancel_shift(EMPLOYER, dropped.id)
    assert [s.id for s in await services.escrow.sync_pending()] == [paid.id]
    assert (await services.escrow.deposit_for(dropped.id)).status == "cancelled"
    assert await services.escrow.handle_webhook("unknown") is None


async def test_escrow_disabled_keeps_old_flow(db, clock):
    services = Services.build(db, clock, Settings(bot_token="42:TEST", npd_check="fake", pricing="flat"))
    assert not services.escrow.enabled
    await make_employer(services, user_id=EMPLOYER)
    await make_worker(services, user_id=WORKER)
    shift = await make_shift(services, start=START)
    await services.bookings.book(WORKER, shift.id)  # без оплаты, как раньше
    assert await services.escrow.booking_escrow(await services.bookings.require(1), shift) is None
    with pytest.raises(DomainError, match="не подключена"):
        await services.escrow.start_funding(EMPLOYER, shift.id)


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "1:x")
    monkeypatch.setenv("PAYMENT_PROVIDER", "yookassa")
    with pytest.raises(RuntimeError, match="YOOKASSA_SHOP_ID"):
        Settings.from_env()
    monkeypatch.setenv("YOOKASSA_SHOP_ID", "123")
    monkeypatch.setenv("YOOKASSA_SECRET_KEY", "test_secret")
    monkeypatch.setenv("ESCROW_FEE_PCT", "5")
    s = Settings.from_env()
    assert s.funding_required and s.escrow_fee_pct == 5 and s.yookassa_shop_id == "123"
    monkeypatch.setenv("PAYMENT_PROVIDER", "paypal")
    with pytest.raises(RuntimeError, match="PAYMENT_PROVIDER"):
        Settings.from_env()
