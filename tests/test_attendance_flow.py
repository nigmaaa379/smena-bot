"""Сквозные сценарии отметок на смене через Dispatcher."""
from datetime import timedelta

import pytest

from smena_bot.bot import keyboards as kb
from smena_bot.bot.handlers.attendance import CheckInCb, ConfirmCb, NoShowCb
from tests.conftest import NOW
from tests.factories import SIMF, make_employer, make_shift, make_worker

WORKER, EMPLOYER, STRANGER = 100, 200, 300
START = NOW + timedelta(days=1)


@pytest.fixture
async def world(harness):
    h = harness
    await make_employer(h.services)
    await make_worker(h.services, user_id=WORKER)
    shift = await make_shift(h.services, start=START, title="Грузчик")
    booking = await h.services.bookings.book(WORKER, shift.id)
    return h, shift, booking


async def open_check_in(h, clock, at=START):
    clock.set(at)
    await h.send(WORKER, kb.BTN_MY_SHIFTS)
    await h.click(WORKER, "Я на месте")
    assert "Отправьте геопозицию" in h.last_text(WORKER)


async def test_check_in_by_location_notifies_employer(world, clock):
    h, shift, booking = world
    await open_check_in(h, clock)
    await h.send_location(WORKER, *SIMF)
    assert "Вы на смене" in h.last_text(WORKER)
    assert "отметился" in h.last_text(EMPLOYER)
    assert (await h.services.bookings.get(booking.id)).status == "checked_in"


async def test_forwarded_location_rejected(world, clock):
    h, _, booking = world
    await open_check_in(h, clock)
    await h.send_location(WORKER, *SIMF, forwarded_from=STRANGER)
    assert "Пересланная" in h.last_text(WORKER)
    assert (await h.services.bookings.get(booking.id)).status == "booked"


async def test_too_far_then_code(world, clock):
    h, shift, booking = world
    await open_check_in(h, clock)
    await h.send_location(WORKER, SIMF[0] + 0.05, SIMF[1])
    assert "м от объекта" in h.last_text(WORKER)
    await h.send(WORKER, "привет")
    assert "4-значный код" in h.last_text(WORKER)
    wrong = "0000" if shift.checkin_code != "0000" else "1111"
    await h.send(WORKER, wrong)
    assert "Неверный код" in h.last_text(WORKER)
    await h.send(WORKER, shift.checkin_code)
    assert "Вы на смене" in h.last_text(WORKER)


async def test_check_in_too_early(world, clock):
    h, _, _ = world
    await open_check_in(h, clock, at=START - timedelta(hours=2))
    await h.send_location(WORKER, *SIMF)
    assert "Отметиться можно с" in h.last_text(WORKER)


async def test_cannot_check_in_foreign_booking(world, clock):
    h, _, booking = world
    await make_worker(h.services, user_id=STRANGER, phone="+79780000000")
    clock.set(START)
    await h.press(STRANGER, CheckInCb(id=booking.id).pack())
    assert h.alerts()


async def test_full_cycle_check_out_and_confirm(world, clock):
    h, shift, booking = world
    await open_check_in(h, clock)
    await h.send_location(WORKER, *SIMF)
    clock.set(START + timedelta(hours=8))
    await h.send(WORKER, kb.BTN_MY_SHIFTS)
    await h.click(WORKER, "Завершить смену")
    assert "завершил" in h.last_text(EMPLOYER)
    # Чужой не может подтвердить
    await h.press(STRANGER, ConfirmCb(id=booking.id).pack())
    assert (await h.services.bookings.get(booking.id)).status == "checked_out"
    await h.click(EMPLOYER, "Подтвердить смену")
    assert (await h.services.bookings.get(booking.id)).status == "completed"
    assert "подтвердил смену" in h.last_text(WORKER)
    assert "2 500" in h.last_text(WORKER)
    row = await h.services.db.fetchone("SELECT amount, status FROM payouts WHERE booking_id = ?", (booking.id,))
    assert tuple(row) == (2500, "pending")


async def test_employer_detail_shows_code_and_confirm_button(world, clock):
    h, shift, booking = world
    await open_check_in(h, clock)
    await h.send_location(WORKER, *SIMF)
    await h.send(EMPLOYER, kb.BTN_EMPLOYER_SHIFTS)
    await h.click(EMPLOYER, "Грузчик")
    assert shift.checkin_code in h.last_text(EMPLOYER)
    await h.click(EMPLOYER, "Подтвердить: Иван Петров")
    assert (await h.services.bookings.get(booking.id)).status == "completed"


async def test_no_show_button_after_window(world, clock):
    h, shift, booking = world
    clock.set(START + timedelta(minutes=30))
    await h.send(EMPLOYER, kb.BTN_EMPLOYER_SHIFTS)
    await h.click(EMPLOYER, "Грузчик")
    with pytest.raises(AssertionError):
        h.button_data(EMPLOYER, "Не вышел")
    clock.set(START + timedelta(minutes=61))
    await h.send(EMPLOYER, kb.BTN_EMPLOYER_SHIFTS)
    await h.click(EMPLOYER, "Грузчик")
    await h.click(EMPLOYER, "Не вышел")
    assert (await h.services.bookings.get(booking.id)).status == "no_show"
    assert "штраф 1/3" in h.last_text(WORKER)
    # Повторное нажатие не даёт второй штраф
    await h.press(EMPLOYER, NoShowCb(id=booking.id).pack())
    assert (await h.services.users.get(WORKER)).strikes == 1
