import asyncio
from datetime import timedelta

import pytest

from smena_bot.bot.scheduler import Scheduler
from tests.conftest import NOW
from tests.factories import SIMF, make_employer, make_shift, make_worker

WORKER, EMPLOYER = 100, 200
START = NOW + timedelta(days=1)


@pytest.fixture
async def world(harness):
    h = harness
    await make_employer(h.services)
    await make_worker(h.services, user_id=WORKER)
    shift = await make_shift(h.services, start=START, title="Грузчик", hours=8)
    booking = await h.services.bookings.book(WORKER, shift.id)
    return h, Scheduler(h.bot, h.services, interval_s=0.01), shift, booking


async def test_reminder_sent_once(world, clock):
    h, sched, shift, booking = world
    clock.set(START - timedelta(hours=3))
    assert (await sched.tick())["reminders"] == 0
    clock.set(START - timedelta(minutes=119))
    assert (await sched.tick())["reminders"] == 1
    assert "Напоминание" in h.last_text(WORKER) and "02.06 в 09:00" in h.last_text(WORKER)
    assert "ci:" in h.button_data(WORKER, "Я на месте")
    assert (await sched.tick())["reminders"] == 0  # повторно не шлём


async def test_no_reminder_for_cancelled(world, clock):
    h, sched, shift, booking = world
    await h.services.bookings.cancel_by_worker(WORKER, booking.id)
    clock.set(START - timedelta(minutes=60))
    assert (await sched.tick())["reminders"] == 0


async def test_auto_no_show_and_strike(world, clock, settings):
    h, sched, shift, booking = world
    clock.set(START + timedelta(minutes=settings.no_show_after_min - 1))
    assert (await sched.tick())["no_shows"] == 0
    clock.set(START + timedelta(minutes=settings.no_show_after_min + 1))
    assert (await sched.tick())["no_shows"] == 1
    assert "штраф 1/3" in h.last_text(WORKER)
    assert "не отметился" in h.last_text(EMPLOYER)
    assert (await h.services.users.get(WORKER)).strikes == 1
    assert (await sched.tick())["no_shows"] == 0


async def test_auto_confirm_creates_payout_and_closes_shift(world, clock, settings):
    h, sched, shift, booking = world
    clock.set(START)
    await h.services.attendance.check_in_by_location(WORKER, booking.id, *SIMF)
    clock.set(shift.ends_at + timedelta(hours=settings.auto_confirm_after_h - 1))
    report = await sched.tick()
    assert report["auto_confirmed"] == 0 and report["closed"] == 0
    clock.set(shift.ends_at + timedelta(hours=settings.auto_confirm_after_h))
    report = await sched.tick()
    assert report["auto_confirmed"] == 1 and report["closed"] == 1
    assert (await h.services.bookings.get(booking.id)).status == "completed"
    assert "подтверждена автоматически" in h.last_text(WORKER)
    assert "подтверждена автоматически" in h.last_text(EMPLOYER)
    assert h.button_data(WORKER, "5⭐").startswith("rt:")
    assert (await h.services.payouts.pending_summary()) == (1, shift.pay)
    assert (await h.services.shifts.get(shift.id)).status == "closed"


async def test_shift_not_closed_while_pending_confirmation(world, clock, settings):
    h, sched, shift, booking = world
    clock.set(START)
    await h.services.attendance.check_in_by_location(WORKER, booking.id, *SIMF)
    clock.set(shift.ends_at + timedelta(hours=1))
    assert await h.services.shifts.close_finished() == 0


async def test_failing_job_does_not_stop_others(world, clock, monkeypatch):
    h, sched, shift, booking = world

    async def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(h.services.bookings, "claim_due_reminders", boom)
    clock.set(START + timedelta(hours=2))
    report = await sched.tick()
    assert report["reminders"] == -1 and report["no_shows"] == 1


async def test_run_and_graceful_stop(world):
    h, sched, *_ = world
    task = sched.start()
    await asyncio.sleep(0.05)
    await sched.stop()
    assert task.done() and not task.cancelled()


async def test_control_digest_to_admins(world, clock):
    h, sched, *_ = world
    await h.services.db.execute("INSERT INTO balances (user_id, available, updated_at) VALUES (?, 100, ?)",
                                (EMPLOYER, NOW.isoformat()))
    report = await sched.tick()
    assert report["control"] >= 1
    digests = [t for t in h.texts_to(999) if "Центр контроля" in t]
    assert len(digests) == 1 and "http://testserver/admin" in digests[0]
    assert await h.services.control.unnotified() == []
    clock.set(NOW + timedelta(minutes=5))           # чаще раза в 15 минут не проверяем
    assert (await sched.tick())["control"] == 0
    await h.services.db.execute("UPDATE balances SET available = 200 WHERE user_id = ?", (EMPLOYER,))
    clock.set(NOW + timedelta(minutes=16))
    assert (await sched.tick())["control"] == 0      # та же проблема — без повторного дайджеста
    assert len([t for t in h.texts_to(999) if "Центр контроля" in t]) == 1
    assert (await h.services.control.last_run())["finished_at"].startswith("2027-06-01T09:16")
