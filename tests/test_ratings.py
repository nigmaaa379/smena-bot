from datetime import timedelta

import pytest

from smena_bot.bot.handlers.ratings import RateCb
from smena_bot.services.errors import DomainError
from tests.conftest import NOW
from tests.factories import SIMF, make_employer, make_shift, make_worker
from tests.test_payouts import complete_shift

WORKER, EMPLOYER, STRANGER = 1, 200, 300


@pytest.fixture
async def done(services, clock):
    await make_employer(services)
    await make_worker(services, user_id=WORKER)
    await make_worker(services, user_id=STRANGER, phone="+79780000000")
    return await complete_shift(services, clock, worker_id=WORKER)


async def test_both_sides_rate_and_average_updates(services, done):
    r1 = await services.ratings.rate(WORKER, done.id, 5)
    assert (r1.from_id, r1.to_id) == (WORKER, EMPLOYER)
    r2 = await services.ratings.rate(EMPLOYER, done.id, 4)
    assert r2.to_id == WORKER
    employer, worker = await services.users.get(EMPLOYER), await services.users.get(WORKER)
    assert (employer.rating, employer.rating_count) == (5.0, 1)
    assert (worker.rating, worker.rating_count) == (4.0, 1)
    assert await services.ratings.has_rated(WORKER, done.id)


async def test_rate_once(services, done):
    await services.ratings.rate(WORKER, done.id, 5)
    with pytest.raises(DomainError, match="уже оценили"):
        await services.ratings.rate(WORKER, done.id, 1)
    assert (await services.users.get(EMPLOYER)).rating_count == 1


@pytest.mark.parametrize("score", [0, 6, -1])
async def test_score_range(services, done, score):
    with pytest.raises(DomainError, match="от 1 до 5"):
        await services.ratings.rate(WORKER, done.id, score)


async def test_stranger_and_unknown_booking(services, done):
    for who, bid in ((STRANGER, done.id), (WORKER, 9999)):
        with pytest.raises(DomainError, match="не найдена"):
            await services.ratings.rate(who, bid, 5)


async def test_only_completed_bookings(services, clock, done):
    shift = await make_shift(services, start=NOW + timedelta(days=3))
    booking = await services.bookings.book(WORKER, shift.id)
    with pytest.raises(DomainError, match="подтверждённую"):
        await services.ratings.rate(WORKER, booking.id, 5)
    clock.set(shift.starts_at)
    await services.attendance.check_in_by_location(WORKER, booking.id, *SIMF)
    with pytest.raises(DomainError, match="подтверждённую"):
        await services.ratings.rate(EMPLOYER, booking.id, 5)


async def test_rating_window(services, clock, settings, done):
    shift = await services.shifts.get((await services.bookings.get(done.id)).shift_id)
    clock.set(shift.ends_at + timedelta(days=settings.rating_window_days, minutes=1))
    with pytest.raises(DomainError, match="истёк"):
        await services.ratings.rate(WORKER, done.id, 5)


# --- через бота ------------------------------------------------------------------------

async def test_rating_buttons_after_confirm(harness, clock):
    h = harness
    await make_employer(h.services)
    await make_worker(h.services, user_id=WORKER)
    shift = await make_shift(h.services, start=NOW + timedelta(days=1))
    booking = await h.services.bookings.book(WORKER, shift.id)
    clock.set(shift.starts_at)
    await h.services.attendance.check_in_by_location(WORKER, booking.id, *SIMF)
    await h.send(EMPLOYER, "📋 Смены компании")
    await h.click(EMPLOYER, "Сборщик заказов")
    await h.click(EMPLOYER, "Подтвердить")
    assert "Оцените исполнителя" in h.last_text(EMPLOYER)
    assert "Оцените работодателя" in h.last_text(WORKER)
    await h.click(WORKER, "5⭐")
    await h.click(EMPLOYER, "3⭐")
    assert "Спасибо! Ваша оценка: ⭐⭐⭐⭐⭐" in h.alerts()
    assert any(type(r).__name__ == "EditMessageReplyMarkup" for r in h.session.requests)
    await h.press(WORKER, RateCb(id=booking.id, score=1).pack())
    assert "Вы уже оценили эту смену." in h.alerts()
    assert (await h.services.users.get(EMPLOYER)).rating == 5.0
    assert (await h.services.users.get(WORKER)).rating == 3.0
    await h.send(WORKER, "👤 Профиль")
    assert "⭐ 3.0 (1)" in h.last_text(WORKER)
