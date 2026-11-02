"""Безопасная сделка в Telegram: планировщик публикует оплаченные смены, платит и возвращает остаток."""
from datetime import timedelta

import pytest

from smena_bot.bot.scheduler import Scheduler
from tests.conftest import NOW
from tests.escrow_helpers import funded_shift
from tests import escrow_helpers
from tests.factories import SIMF, make_employer, make_shift, make_worker

# фикстуры безопасной сделки (FakeProvider) вместо общих из conftest
provider, services, settings = escrow_helpers.provider, escrow_helpers.services, escrow_helpers.settings

WORKER, EMPLOYER = 100, 200
START = NOW + timedelta(days=1)


@pytest.fixture
async def world(harness):
    await make_employer(harness.services)
    await make_worker(harness.services, user_id=WORKER)
    await harness.services.users.set_payout_bank(WORKER, "Сбербанк")
    return harness, Scheduler(harness.bot, harness.services, interval_s=0.01)


async def test_scheduler_publishes_paid_shift(world, provider):
    h, sched = world
    shift = await make_shift(h.services, start=START)
    funding, _ = await h.services.escrow.start_funding(EMPLOYER, shift.id)
    assert (await sched.tick())["funded"] == 0
    provider.complete(funding.deposit.provider_payment_id)
    assert (await sched.tick())["funded"] == 1
    assert "Оплата смены" in h.last_text(EMPLOYER)
    assert "Новая смена" in h.last_text(WORKER)
    assert (await sched.tick())["funded"] == 0


async def test_scheduler_pays_out_and_settles(world, provider, clock):
    h, sched = world
    services = h.services
    shift = await funded_shift(services, provider, start=START, pay=2500, slots=2)
    booking = await services.bookings.book(WORKER, shift.id)
    clock.set(START)
    await services.attendance.check_in_by_location(WORKER, booking.id, *SIMF)
    clock.set(shift.ends_at + timedelta(hours=24))
    report = await sched.tick()
    assert report["auto_confirmed"] == 1 and report["paid_out"] == 1
    assert "отправлена по СБП" in h.last_text(WORKER)
    clock.set(shift.ends_at + timedelta(hours=72))
    assert (await sched.tick())["settled"] == 1
    assert "возвращён остаток" in h.last_text(EMPLOYER) and "2 500" in h.last_text(EMPLOYER)


async def test_bot_publish_asks_for_payment(world):
    h, _ = world
    h.services.escrow.provider.auto_succeed = False
    shift = await make_shift(h.services, start=START)
    await h.services.escrow.start_funding(EMPLOYER, shift.id)
    from smena_bot.bot.handlers.employer import _funding_line
    from aiogram.types import InlineKeyboardMarkup

    class Call:
        bot = h.bot
    markup = InlineKeyboardMarkup(inline_keyboard=[])
    line = await _funding_line(Call(), h.services, shift, markup)
    assert "не оплачена" in line and markup.inline_keyboard[0][0].url.startswith("https://")
