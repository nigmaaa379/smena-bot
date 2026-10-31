import asyncio
from datetime import timedelta

import pytest

from smena_bot.services.errors import DomainError
from tests.conftest import NOW
from tests.factories import make_employer, make_shift, make_worker


@pytest.fixture
async def world(services):
    await make_employer(services)
    for uid in (1, 2, 3):
        await make_worker(services, user_id=uid)
    return services


async def test_book_and_slots(world):
    shift = await make_shift(world, slots=2)
    await world.bookings.book(1, shift.id)
    assert (await world.shifts.require(shift.id)).free_slots == 1
    await world.bookings.book(2, shift.id)
    with pytest.raises(DomainError, match="мест не осталось"):
        await world.bookings.book(3, shift.id)
    # полностью занятая смена пропадает из поиска
    assert await world.shifts.list_open("Симферополь") == []


async def test_race_for_last_slot(world):
    shift = await make_shift(world, slots=1)
    results = await asyncio.gather(
        *(world.bookings.book(uid, shift.id) for uid in (1, 2, 3)), return_exceptions=True
    )
    assert sum(not isinstance(r, Exception) for r in results) == 1
    assert len(await world.bookings.roster(shift.id)) == 1


async def test_no_double_booking(world):
    shift = await make_shift(world, slots=5)
    await world.bookings.book(1, shift.id)
    with pytest.raises(DomainError, match="уже записаны"):
        await world.bookings.book(1, shift.id)


async def test_overlapping_shifts_rejected(world):
    a = await make_shift(world, start=NOW + timedelta(days=1), hours=8)
    b = await make_shift(world, start=NOW + timedelta(days=1, hours=4), hours=8)
    c = await make_shift(world, start=NOW + timedelta(days=1, hours=8), hours=4)  # стык — можно
    await world.bookings.book(1, a.id)
    with pytest.raises(DomainError, match="Пересекается"):
        await world.bookings.book(1, b.id)
    await world.bookings.book(1, c.id)


async def test_booking_closes_30_min_before_start(world, clock):
    shift = await make_shift(world, start=NOW + timedelta(hours=2))
    clock.set(NOW + timedelta(hours=1, minutes=40))
    with pytest.raises(DomainError, match="закрыта"):
        await world.bookings.book(1, shift.id)


async def test_blocked_worker_cannot_book(world):
    shift = await make_shift(world)
    await world.users.set_blocked(1, True)
    with pytest.raises(DomainError, match="заблокирован"):
        await world.bookings.book(1, shift.id)


async def test_employer_cannot_book(world):
    shift = await make_shift(world)
    with pytest.raises(DomainError):
        await world.bookings.book(200, shift.id)


async def test_free_cancellation(world):
    shift = await make_shift(world, start=NOW + timedelta(days=2))
    booking = await world.bookings.book(1, shift.id)
    result = await world.bookings.cancel_by_worker(1, booking.id)
    assert not result.late and result.booking.status == "cancelled"
    assert result.worker.strikes == 0
    # место освободилось, можно записаться снова
    await world.bookings.book(1, shift.id)


async def test_late_cancellation_gives_strike_and_blocks(world, clock):
    for i in range(3):
        shift = await make_shift(world, start=NOW + timedelta(days=i + 1, hours=1))
        booking = await world.bookings.book(1, shift.id)
        clock.set(shift.starts_at - timedelta(hours=2))
        result = await world.bookings.cancel_by_worker(1, booking.id)
        assert result.late and result.booking.status == "late_cancel"
        clock.set(NOW)
    assert result.worker.strikes == 3 and result.worker.blocked


async def test_cannot_cancel_foreign_or_started(world, clock):
    shift = await make_shift(world)
    booking = await world.bookings.book(1, shift.id)
    with pytest.raises(DomainError, match="не найдена"):
        await world.bookings.cancel_by_worker(2, booking.id)
    clock.set(shift.starts_at + timedelta(minutes=1))
    with pytest.raises(DomainError, match="началась"):
        await world.bookings.cancel_by_worker(1, booking.id)


async def test_employer_cancels_shift(world):
    shift = await make_shift(world, slots=3)
    await world.bookings.book(1, shift.id)
    await world.bookings.book(2, shift.id)
    notified = await world.bookings.cancel_shift(200, shift.id)
    assert sorted(notified) == [1, 2]
    assert (await world.shifts.require(shift.id)).status == "cancelled"
    views = await world.bookings.list_for_worker(1)
    assert views == []
    with pytest.raises(DomainError):
        await world.bookings.book(3, shift.id)


async def test_only_owner_cancels_shift(world):
    await make_employer(world, user_id=201, inn="500100732259")
    shift = await make_shift(world)
    with pytest.raises(DomainError, match="не найдена"):
        await world.bookings.cancel_shift(201, shift.id)


async def test_list_for_worker_sorted(world):
    late = await make_shift(world, start=NOW + timedelta(days=5))
    soon = await make_shift(world, start=NOW + timedelta(days=1))
    await world.bookings.book(1, late.id)
    await world.bookings.book(1, soon.id)
    views = await world.bookings.list_for_worker(1)
    assert [v.shift.id for v in views] == [soon.id, late.id]
