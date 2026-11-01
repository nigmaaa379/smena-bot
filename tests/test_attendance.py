from datetime import timedelta

import pytest

from smena_bot.db import MIGRATIONS
from smena_bot.services.errors import DomainError
from tests.conftest import NOW
from tests.factories import SIMF, make_employer, make_shift, make_worker

START = NOW + timedelta(days=1)


@pytest.fixture
async def booked(services):
    await make_employer(services)
    await make_worker(services, user_id=1)
    shift = await make_shift(services, start=START)
    booking = await services.bookings.book(1, shift.id)
    return shift, booking


async def test_migrations_applied(db):
    row = await db.fetchone("PRAGMA user_version")
    assert row[0] == len(MIGRATIONS)


async def test_checkin_code_generated(booked):
    shift, _ = booked
    assert len(shift.checkin_code) == 4 and shift.checkin_code.isdigit()


async def test_check_in_window(services, clock, booked):
    shift, booking = booked
    clock.set(START - timedelta(minutes=31))
    with pytest.raises(DomainError, match="Отметиться можно с"):
        await services.attendance.check_in_by_location(1, booking.id, *SIMF)
    clock.set(START + timedelta(minutes=61))
    with pytest.raises(DomainError, match="истекло"):
        await services.attendance.check_in_by_location(1, booking.id, *SIMF)
    clock.set(START - timedelta(minutes=10))
    result = await services.attendance.check_in_by_location(1, booking.id, *SIMF)
    assert result.booking.status == "checked_in" and result.booking.checkin_at == clock.now()


async def test_check_in_too_far(services, clock, booked):
    _, booking = booked
    clock.set(START)
    with pytest.raises(DomainError, match="м от объекта"):
        await services.attendance.check_in_by_location(1, booking.id, SIMF[0] + 0.01, SIMF[1])  # ~1.1 км
    result = await services.attendance.check_in_by_location(1, booking.id, SIMF[0] + 0.002, SIMF[1])  # ~220 м
    assert result.booking.status == "checked_in"


async def test_check_in_by_code(services, clock, booked):
    shift, booking = booked
    clock.set(START)
    with pytest.raises(DomainError, match="Неверный код"):
        await services.attendance.check_in_by_code(1, booking.id, "0000" if shift.checkin_code != "0000" else "1111")
    result = await services.attendance.check_in_by_code(1, booking.id, f" {shift.checkin_code} ")
    assert result.booking.status == "checked_in"
    with pytest.raises(DomainError, match="уже отметились"):
        await services.attendance.check_in_by_code(1, booking.id, shift.checkin_code)


async def test_foreign_worker_cannot_check_in(services, clock, booked):
    _, booking = booked
    await make_worker(services, user_id=2)
    clock.set(START)
    with pytest.raises(DomainError, match="не найдена"):
        await services.attendance.check_in_by_location(2, booking.id, *SIMF)


async def test_full_cycle_creates_payout(services, clock, booked):
    shift, booking = booked
    clock.set(START)
    await services.attendance.check_in_by_location(1, booking.id, *SIMF)
    with pytest.raises(DomainError, match="не найдена"):
        await services.attendance.confirm(201, booking.id)  # чужой работодатель
    clock.set(START + timedelta(hours=8))
    result = await services.attendance.check_out(1, booking.id)
    assert result.booking.status == "checked_out"
    result = await services.attendance.confirm(200, booking.id)
    assert result.booking.status == "completed"
    payout = await services.db.fetchone("SELECT * FROM payouts WHERE booking_id = ?", (booking.id,))
    assert payout["amount"] == shift.pay and payout["status"] == "pending"
    with pytest.raises(DomainError):
        await services.attendance.confirm(200, booking.id)  # повторно — нельзя


async def test_confirm_requires_check_in(services, clock, booked):
    _, booking = booked
    clock.set(START + timedelta(hours=2))
    with pytest.raises(DomainError, match="отметился"):
        await services.attendance.confirm(200, booking.id)


async def test_checkout_requires_checkin(services, booked):
    _, booking = booked
    with pytest.raises(DomainError, match="Сначала отметьте"):
        await services.attendance.check_out(1, booking.id)


async def test_no_show_by_employer(services, clock, booked):
    _, booking = booked
    clock.set(START + timedelta(minutes=30))
    with pytest.raises(DomainError, match="после закрытия окна"):
        await services.attendance.mark_no_show(200, booking.id)
    clock.set(START + timedelta(minutes=61))
    result = await services.attendance.mark_no_show(200, booking.id)
    assert result.booking.status == "no_show"
    assert (await services.users.get(1)).strikes == 1


async def test_auto_no_shows(services, clock, booked):
    shift, booking = booked
    await make_worker(services, user_id=2)
    second = await services.bookings.book(2, shift.id)
    clock.set(START)
    await services.attendance.check_in_by_code(2, second.id, shift.checkin_code)
    clock.set(START + timedelta(minutes=59))
    assert await services.attendance.auto_no_shows() == []
    clock.set(START + timedelta(minutes=60))
    results = await services.attendance.auto_no_shows()
    assert [r.booking.id for r in results] == [booking.id]
    assert results[0].worker.strikes == 1
    assert (await services.bookings.require(second.id)).status == "checked_in"
    assert await services.attendance.auto_no_shows() == []  # идемпотентно
