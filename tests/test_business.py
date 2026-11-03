"""Бизнес-модель: тарифы, своя команда, ранний доступ, гарантия, мгновенные выплаты, перевод в штат."""
from dataclasses import replace
from datetime import timedelta

import pytest

from smena_bot.config import Settings
from smena_bot.services import pricing
from smena_bot.services.bookings import booking_open
from smena_bot.services.container import Services
from smena_bot.services.errors import ConflictError, DomainError, NotFoundError, PermissionDeniedError
from smena_bot.services.legal import offer_sections
from smena_bot.services.payments import FakeProvider
from smena_bot.services.wallet import balance_of, credit_balance
from tests.conftest import NOW
from tests.factories import SIMF, make_employer, make_shift, make_worker

EMPLOYER, WORKER, OTHER, THIRD = 200, 100, 101, 102
START = NOW + timedelta(days=1)


@pytest.fixture
async def world(services):
    await make_employer(services, user_id=EMPLOYER)
    for uid in (WORKER, OTHER, THIRD):
        await make_worker(services, user_id=uid)
        await services.users.set_payout_bank(uid, "Сбербанк")


async def topup(services, amount, user_id=EMPLOYER):
    await credit_balance(services.db, services.clock.now().isoformat(), user_id, amount, kind="topup")


# --- чистые расчёты -------------------------------------------------------------------------
def test_quote_reserves_new_pair_rate_with_options_and_vat():
    rates = pricing.rates_for(pricing.TARIFFS["start"], 22)
    q = pricing.quote(3000, 2, pricing.Options(guarantee=True, urgent=True, insurance=True), rates)
    assert (q.amount, q.commission, q.guarantee, q.urgent, q.insurance) == (6000, 900, 300, 199, 58)
    assert (q.vat, q.fee, q.total) == (321, 1778, 7778)
    team = pricing.quote(3000, 2, pricing.Options(audience="team"), rates)
    assert team.team_only and team.commission == 360  # «только своей команде» — сразу ставка команды


def test_actual_charges_team_rate_and_only_worked_places():
    rates = pricing.rates_for(pricing.TARIFFS["start"], 22)
    worked = [pricing.Worked(3000, True), pricing.Worked(3000, False), pricing.Worked(0, False)]
    a = pricing.actual(worked, pricing.Options(), rates)
    assert (a.commission, a.vat, a.fee, a.commission_pct) == (180 + 450, 139, 769, 10.5)
    assert pricing.actual([], pricing.Options(urgent=True, insurance=True), rates).fee == 0


def test_tariff_helpers():
    business, network = pricing.TARIFFS["business"], pricing.TARIFFS["network"]
    assert business.price(3) == 14_700 and network.price(5) == 14_900
    assert pricing.rates_for(network, 22).guarantee_pct == 0  # гарантия включена в «Сеть»
    assert pricing.switch_charge(business, 1, 15, network, 1) == 14_900 - 2_450
    assert pricing.hire_fee(pricing.TARIFFS["start"], 120) == 15_000
    assert pricing.hire_fee(pricing.TARIFFS["start"], pricing.FREE_HIRE_HOURS) == 0
    assert pricing.instant_fee(5000, reliable=False) == 50 and pricing.instant_fee(5000, reliable=True) == 0
    assert pricing.with_vat(4900, 22) == 5978
    assert [t["code"] for t in pricing.catalog(22)["tariffs"]] == ["start", "business", "network"]


def test_flat_mode_has_no_vat_or_options():
    rates = pricing.flat_rates(10)
    q = pricing.quote(2000, 2, pricing.Options(guarantee=True, urgent=True, insurance=True), rates)
    assert (q.commission, q.guarantee, q.urgent, q.insurance, q.vat) == (400, 0, 0, 0, 0)


# --- подписка -------------------------------------------------------------------------------
async def test_subscription_change_needs_balance_and_downgrade_waits_for_period_end(services, world, clock):
    with pytest.raises(ConflictError, match="Пополните баланс"):
        await services.billing.change(EMPLOYER, "business")
    with pytest.raises(DomainError, match="от 1 до 20 точек"):
        await services.billing.preview(EMPLOYER, "business", 21)
    with pytest.raises(PermissionDeniedError):
        await services.billing.change(WORKER, "business")
    await topup(services, 30_000)
    assert await services.billing.preview(EMPLOYER, "business") == 5978
    sub, charged = await services.billing.change(EMPLOYER, "business")
    assert charged == 5978 and sub.tariff.code == "business" and sub.until == NOW + timedelta(days=30)
    assert await balance_of(services.db, EMPLOYER) == 30_000 - 5978
    rates = services.billing.rates(await services.users.require(EMPLOYER))
    assert (rates.new_pct, rates.team_pct, rates.guarantee_pct) == (12, 3, 3)
    # повышение до «Сети»: минус неиспользованный остаток «Бизнеса»
    clock.set(NOW + timedelta(days=15))
    assert await services.billing.preview(EMPLOYER, "network") == pricing.with_vat(14_900 - 2_450, 22)
    # переход на «Старт» — с конца периода, а пока действует «Бизнес»
    sub, charged = await services.billing.change(EMPLOYER, "start")
    assert charged == 0 and sub.tariff.code == "business" and sub.next.code == "start"
    sub, _ = await services.billing.change(EMPLOYER, "business")  # передумали
    assert sub.next is None
    await services.billing.change(EMPLOYER, "start")
    clock.set(NOW + timedelta(days=31))
    [event] = await services.billing.renew_due()
    assert event.event == "downgraded" and event.user.tariff == "start" and event.user.tariff_until is None


async def test_subscription_renews_from_balance_or_expires(services, world, clock):
    await topup(services, 5978 * 2)
    await services.billing.change(EMPLOYER, "business")
    clock.set(NOW + timedelta(days=30, minutes=1))
    [event] = await services.billing.renew_due()
    assert event.event == "renewed" and event.charged == 5978
    assert event.user.tariff_until == NOW + timedelta(days=60)
    assert await services.billing.renew_due() == []
    clock.set(NOW + timedelta(days=60, minutes=1))
    [event] = await services.billing.renew_due()
    assert event.event == "expired" and event.user.tariff == "start"


async def test_network_includes_guarantee(services, world):
    await topup(services, 20_000)
    await services.billing.change(EMPLOYER, "network")
    shift = await make_shift(services, start=START)
    assert shift.guarantee
    q = await services.escrow.quote(shift)
    assert q.guarantee == 0 and q.commission == pricing.pct(5000, 10)


# --- своя команда ---------------------------------------------------------------------------
async def test_team_invite_auto_join_and_rates(services, world, clock):
    code = await services.team.code(EMPLOYER)
    assert await services.team.code(EMPLOYER) == code and len(code) >= 6
    member, employer = await services.team.join(WORKER, f"team_{code.lower()}")
    assert member.source == "invite" and employer.id == EMPLOYER
    assert await services.team.is_team(EMPLOYER, WORKER, START)
    with pytest.raises(NotFoundError):
        await services.team.join(OTHER, "NOPE1234")
    with pytest.raises(PermissionDeniedError):
        await services.team.join(EMPLOYER, code)
    # OTHER — новая пара: ставка команды только после трёх подтверждённых смен
    for day in range(3):
        start = START + timedelta(days=day)
        clock.set(NOW + timedelta(days=day))
        shift = await make_shift(services, start=start, slots=1)
        assert not await services.team.is_team(EMPLOYER, OTHER, start)
        booking = await services.bookings.book(OTHER, shift.id)
        clock.set(start)
        await services.attendance.check_in_by_location(OTHER, booking.id, *SIMF)
        clock.set(start + timedelta(hours=8))
        await services.attendance.check_out(OTHER, booking.id)
        await services.attendance.confirm(EMPLOYER, booking.id)
    assert await services.team.is_member(EMPLOYER, OTHER)
    assert (await services.team.member(EMPLOYER, OTHER)).source == "auto"
    assert await services.team.is_team(EMPLOYER, OTHER, START + timedelta(days=5))
    views = {v.worker.id: v for v in await services.team.members(EMPLOYER)}
    assert views[WORKER].team_rate and views[OTHER].stats.completed == 3
    assert [t.employer.id for t in await services.team.teams_of(WORKER)] == [EMPLOYER]
    await services.team.leave(WORKER, EMPLOYER)
    assert not await services.team.is_member(EMPLOYER, WORKER)
    with pytest.raises(NotFoundError):
        await services.team.remove(EMPLOYER, WORKER)
    old = code
    assert await services.team.code(EMPLOYER, regenerate=True) != old
    with pytest.raises(NotFoundError):
        await services.team.join(THIRD, old)


async def test_team_only_shift(services, world):
    await services.team.join(WORKER, await services.team.code(EMPLOYER))
    shift = await services.shifts.create(EMPLOYER, _draft(audience="team"))
    assert await services.shifts.list_open("Симферополь", viewer_id=OTHER) == []
    assert await services.shifts.list_open("Симферополь") == []
    assert [s.id for s in await services.shifts.list_open("Симферополь", viewer_id=WORKER)] == [shift.id]
    with pytest.raises(PermissionDeniedError, match="только для своей команды"):
        await services.bookings.book(OTHER, shift.id)
    await services.bookings.book(WORKER, shift.id)
    assert await services.team.recipients(shift, "rest") == []


async def test_early_access_for_team_then_everyone(db, clock, settings, world):
    services = Services.build(db, clock, replace(settings, early_access_min=15))
    await services.team.join(WORKER, await services.team.code(EMPLOYER))
    shift = await make_shift(services, start=START)
    urgent = await services.shifts.create(EMPLOYER, _draft(urgent=True, title="Срочно"))
    assert [s.id for s in await services.shifts.list_open("Симферополь", viewer_id=OTHER)] == [urgent.id]
    assert {s.id for s in await services.shifts.list_open("Симферополь", viewer_id=WORKER)} == {shift.id, urgent.id}
    assert await services.team.recipients(shift, "first") == [WORKER]
    with pytest.raises(ConflictError, match="Запись для всех откроется"):
        await services.bookings.book(OTHER, shift.id)
    await services.bookings.book(WORKER, shift.id)
    assert await services.shifts.claim_second_wave() == []
    clock.set(NOW + timedelta(minutes=16))
    assert [s.id for s in await services.shifts.claim_second_wave()] == [shift.id]
    assert set(await services.team.recipients(shift, "rest")) == {OTHER, THIRD}
    await services.bookings.book(OTHER, shift.id)


def _draft(**kw):
    from smena_bot.services.shifts import ShiftDraft

    data = dict(title="Сборщик заказов", category="warehouse", city="Симферополь", address="ул. Киевская, 1",
                lat=SIMF[0], lon=SIMF[1], starts_at=START, ends_at=START + timedelta(hours=8), pay=2500, slots=2)
    data.update(kw)
    return ShiftDraft(**data)


async def test_contacts_open_after_first_shift_or_two_hours_before(services, world, clock):
    shift = await make_shift(services, start=START)
    assert not await services.team.contacts_open(EMPLOYER, OTHER, shift)
    clock.set(START - timedelta(hours=2))
    assert await services.team.contacts_open(EMPLOYER, OTHER, shift)
    clock.set(NOW)
    await services.team.join(WORKER, await services.team.code(EMPLOYER))
    assert await services.team.contacts_open(EMPLOYER, WORKER, shift)


# --- гарантия выхода ------------------------------------------------------------------------
async def test_guarantee_allows_replacement_after_start(services, world, clock):
    plain = await make_shift(services, start=START, title="Обычная")
    sure = await services.shifts.create(EMPLOYER, _draft(guarantee=True, title="С гарантией"))
    clock.set(START + timedelta(minutes=30))
    assert booking_open(sure, clock.now()) and not booking_open(plain, clock.now())
    assert [s.id for s in await services.shifts.list_open("Симферополь", viewer_id=WORKER)] == [sure.id]
    with pytest.raises(ConflictError):
        await services.bookings.book(WORKER, plain.id)
    booking = await services.bookings.book(WORKER, sure.id)
    # окно отметки считается от записи на замену, а не от начала смены
    clock.set(START + timedelta(minutes=50))
    await services.attendance.check_in_by_location(WORKER, booking.id, *SIMF)
    clock.set(START + timedelta(hours=3))
    assert not booking_open(sure, clock.now())


async def test_control_flags_guarantee_gap_and_low_balance(services, world, clock):
    sure = await services.shifts.create(EMPLOYER, _draft(guarantee=True, starts_at=NOW + timedelta(hours=2),
                                                         ends_at=NOW + timedelta(hours=10)))
    [gap] = await services.control._check_guarantee_gap(clock.now())
    assert gap.shift_id == sure.id and gap.severity == "warning" and "0 из 2" in gap.title
    clock.set(NOW + timedelta(hours=2, minutes=30))
    [gap] = await services.control._check_guarantee_gap(clock.now())
    assert gap.severity is None  # уже идёт — критично по умолчанию
    clock.set(NOW)
    await topup(services, 5978)
    await services.billing.change(EMPLOYER, "business")
    assert await services.control._check_tariff_low_balance(clock.now()) == []
    clock.set(NOW + timedelta(days=28))
    [low] = await services.control._check_tariff_low_balance(clock.now())
    assert low.user_ids == (EMPLOYER,) and "5 978" in low.detail
    kpis = {k["key"]: k["value"] for k in await services.control.kpis()}
    assert kpis["subscriptions"] == 5978 and kpis["revenue"] >= 5978


# --- перевод в штат -------------------------------------------------------------------------
async def test_hire_offer_debits_and_refunds(services, world, clock):
    code = await services.team.code(EMPLOYER)
    for uid in (WORKER, OTHER, THIRD):
        await services.team.join(uid, code)
    with pytest.raises(ConflictError, match="недостаточно денег"):
        await services.team.offer_hire(EMPLOYER, WORKER)
    await topup(services, 3 * 18_300)
    offer = await services.team.offer_hire(EMPLOYER, WORKER, "Ждём в штате")
    assert offer.fee == 18_300 and offer.status == "pending"
    assert await balance_of(services.db, EMPLOYER) == 2 * 18_300
    with pytest.raises(ConflictError, match="уже отправлено"):
        await services.team.offer_hire(EMPLOYER, WORKER)
    declined = await services.team.decide_hire(WORKER, offer.id, False)
    assert declined.status == "declined" and await balance_of(services.db, EMPLOYER) == 3 * 18_300
    # согласие: исполнитель больше не берёт смены этой компании через сервис (422-ФЗ)
    offer = await services.team.offer_hire(EMPLOYER, OTHER)
    with pytest.raises(NotFoundError):
        await services.team.decide_hire(WORKER, offer.id, True)
    accepted = await services.team.decide_hire(OTHER, offer.id, True)
    assert accepted.status == "accepted" and await services.team.is_hired(EMPLOYER, OTHER)
    shift = await make_shift(services, start=START)
    assert shift.id not in [s.id for s in await services.shifts.list_open("Симферополь", viewer_id=OTHER)]
    with pytest.raises(PermissionDeniedError):
        await services.bookings.book(OTHER, shift.id)
    with pytest.raises(ConflictError):
        await services.team.join(OTHER, code)
    assert OTHER not in await services.team.recipients(shift, "replacement")
    # без ответа за hire_offer_days — предложение истекает, деньги возвращаются
    offer = await services.team.offer_hire(EMPLOYER, THIRD)
    assert [o.id for o, _ in await services.team.offers_for_worker(THIRD)] == [offer.id]
    clock.set(NOW + timedelta(days=services.settings.hire_offer_days, minutes=1))
    [expired] = await services.team.expire_offers()
    assert expired.status == "expired"
    assert await balance_of(services.db, EMPLOYER) == 2 * 18_300
    with pytest.raises(ConflictError):
        await services.team.decide_hire(THIRD, offer.id, True)


async def test_hire_requires_relationship_and_cancel_refunds(services, world):
    with pytest.raises(NotFoundError):
        await services.team.offer_hire(EMPLOYER, WORKER)
    await services.team.join(WORKER, await services.team.code(EMPLOYER))
    await topup(services, 18_300)
    offer = await services.team.offer_hire(EMPLOYER, WORKER)
    cancelled = await services.team.cancel_hire(EMPLOYER, offer.id)
    assert cancelled.status == "cancelled" and await balance_of(services.db, EMPLOYER) == 18_300
    entries = await services.db.fetchall("SELECT kind, amount FROM balance_entries WHERE user_id = ? ORDER BY id",
                                         (EMPLOYER,))
    assert [(e["kind"], e["amount"]) for e in entries] == [("topup", 18_300), ("hire", -18_300),
                                                           ("refund", 18_300)]


# --- уровни ---------------------------------------------------------------------------------
async def test_new_worker_level_hint(services, world):
    level = await services.team.level(await services.users.require(WORKER))
    assert level.code == "new" and not level.instant_free and "ещё 10 подтверждённых смен" in level.hint


# --- оплата смены и расчёт по тарифу ----------------------------------------------------------
@pytest.fixture
def provider():
    return FakeProvider(auto_succeed=False)


@pytest.fixture
def escrow_services(db, clock, provider):
    settings = Settings(bot_token="42:TEST", npd_check="fake", admin_ids=frozenset({999}), payment_provider="fake",
                        access_ttl_min=30 * 24 * 60, offer_required=0, early_access_min=0, payout_delay_h=24)
    return Services.build(db, clock, settings, provider=provider)


async def _fund(services, provider, **kw):
    shift = await make_shift(services, start=START, **kw)
    funding, _ = await services.escrow.start_funding(EMPLOYER, shift.id)
    provider.complete(funding.deposit.provider_payment_id)
    funding, _ = await services.escrow.refresh_funding(EMPLOYER, shift.id)
    return funding


async def _work(services, clock, worker_id, shift):
    clock.set(NOW)
    booking = await services.bookings.book(worker_id, shift.id)
    clock.set(START)
    await services.attendance.check_in_by_location(worker_id, booking.id, *SIMF)
    clock.set(START + timedelta(hours=8))
    await services.attendance.check_out(worker_id, booking.id)
    await services.attendance.confirm(EMPLOYER, booking.id)
    return booking


async def test_settlement_charges_team_rate_and_returns_rest(escrow_services, provider, clock):
    services = escrow_services
    await make_employer(services, user_id=EMPLOYER)
    for uid in (WORKER, OTHER):
        await make_worker(services, user_id=uid)
        await services.users.set_payout_bank(uid, "Сбербанк")
    await services.team.join(WORKER, await services.team.code(EMPLOYER))  # свой человек — ставка команды
    funding = await _fund(services, provider, pay=3000, slots=2)
    assert (funding.quote.commission, funding.quote.vat, funding.quote.fee) == (900, 198, 1098)
    assert funding.deposit.fee == 1098 and funding.deposit.rates
    await _work(services, clock, WORKER, funding.shift)
    await _work(services, clock, OTHER, funding.shift)
    # обычная выплата — через payout_delay_h, «Получить сейчас» — сразу за 1 %
    assert await services.escrow.execute_payouts() == []
    payout_id = (await services.db.fetchone("SELECT id FROM payouts WHERE worker_id = ?", (WORKER,)))["id"]
    assert await services.team.make_instant(WORKER, payout_id) == 30
    assert await services.escrow.execute_payouts() == [payout_id]
    assert provider.payout_requests[-1]["amount"] == 2970
    with pytest.raises(ConflictError):
        await services.team.make_instant(WORKER, payout_id)
    clock.set(START + timedelta(hours=8 + 24))
    assert len(await services.escrow.execute_payouts()) == 1
    assert provider.payout_requests[-1]["amount"] == 3000
    clock.set(START + timedelta(hours=8 + 72))
    await services.shifts.close_finished()
    [deposit] = await services.escrow.settle_finished()
    # 6 % своей команде + 15 % новой паре + НДС 22 %
    assert deposit.fee_charged == 769 and deposit.refunded_amount == 1098 - 769
    charged = (await services.escrow.funding(await services.shifts.require(funding.shift.id))).charged
    assert (charged.commission, charged.fee) == (630, 769)
    kpis = {k["key"]: k["value"] for k in await services.control.kpis(days=90)}
    assert kpis["commission"] == 769 and kpis["instant_fees"] == 30


async def test_instant_payouts_setting_applies_to_new_accruals(escrow_services, provider, clock):
    services = escrow_services
    await make_employer(services, user_id=EMPLOYER)
    await make_worker(services, user_id=WORKER)
    await services.users.set_payout_bank(WORKER, "Сбербанк")
    await services.users.set_instant_payouts(WORKER, True)
    funding = await _fund(services, provider, pay=2000, slots=1)
    await _work(services, clock, WORKER, funding.shift)
    assert len(await services.escrow.execute_payouts()) == 1
    assert provider.payout_requests[-1]["amount"] == 1980


async def test_cancelled_shift_returns_whole_fee(escrow_services, provider, clock):
    services = escrow_services
    await make_employer(services, user_id=EMPLOYER)
    funding = await _fund(services, provider, pay=2000, slots=2)
    await services.bookings.cancel_shift(EMPLOYER, funding.shift.id)
    [deposit] = await services.escrow.settle_finished()
    assert deposit.fee_charged == 0 and deposit.refunded_amount == 4000 + funding.deposit.fee


# --- оферта ---------------------------------------------------------------------------------
def test_offer_describes_tariffs_and_anti_bypass(settings):
    text = "\n".join(line for _, lines in offer_sections(settings) for line in lines)
    assert "Тариф «Старт»: без абонентской платы; комиссия 15 %" in text
    assert "4 900 ₽ за 30 дней за каждую точку" in text and "НДС 22 %" in text
    assert "В течение 12 месяцев" in text and "мгновенная выплата" in text
    flat = "\n".join(line for _, lines in offer_sections(replace(settings, pricing="flat", escrow_fee_pct=10))
                     for line in lines)
    assert "Вознаграждение Оператора — 10 %" in flat and "Тариф «Старт»" not in flat
