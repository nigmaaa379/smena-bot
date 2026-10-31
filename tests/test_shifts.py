from datetime import date, datetime, timedelta

import pytest

from smena_bot.services.errors import DomainError
from smena_bot.services.validation import parse_positive_int, parse_shift_date, parse_time_range
from tests.conftest import NOW
from tests.factories import make_employer, make_shift

TODAY = NOW.date()


def test_parse_shift_date():
    assert parse_shift_date("сегодня", TODAY) == TODAY
    assert parse_shift_date("Завтра", TODAY) == TODAY + timedelta(days=1)
    assert parse_shift_date("15.07", TODAY) == date(2027, 7, 15)
    assert parse_shift_date("15.05", TODAY) == date(2028, 5, 15)  # уже прошла — следующий год
    assert parse_shift_date("01.09.2027", TODAY) == date(2027, 9, 1)
    for bad in ("32.01", "29.02.2027", "1/2", "завтра утром"):
        with pytest.raises(DomainError):
            parse_shift_date(bad, TODAY)
    assert parse_shift_date("29.02", date(2028, 1, 10)) == date(2028, 2, 29)


def test_parse_time_range_day_and_night():
    day = date(2027, 6, 2)
    assert parse_time_range("08:00-20:00", day) == (datetime(2027, 6, 2, 8), datetime(2027, 6, 2, 20))
    assert parse_time_range("9.30 – 18.00", day)[0] == datetime(2027, 6, 2, 9, 30)
    start, end = parse_time_range("20:00-08:00", day)
    assert end == datetime(2027, 6, 3, 8)
    # конец месяца — ночная смена переходит на следующий месяц
    assert parse_time_range("22:00-06:00", date(2027, 6, 30))[1] == datetime(2027, 7, 1, 6)
    for bad in ("8-20", "25:00-26:00", "08:00"):
        with pytest.raises(DomainError):
            parse_time_range(bad, day)


def test_parse_positive_int():
    assert parse_positive_int("2 500 ₽", field="Оплата", min_value=300, max_value=50000) == 2500
    assert parse_positive_int("3000 руб.", field="Оплата", min_value=300, max_value=50000) == 3000
    with pytest.raises(DomainError):
        parse_positive_int("100", field="Оплата", min_value=300, max_value=50000)
    with pytest.raises(DomainError):
        parse_positive_int("много", field="Оплата", min_value=300, max_value=50000)


async def test_create_and_get_shift(services):
    await make_employer(services)
    shift = await make_shift(services)
    assert shift.id == 1 and shift.region == "Крым" and shift.status == "open"
    assert shift.free_slots == 2 and shift.hours == 8


async def test_unverified_employer_cannot_publish(services):
    await make_employer(services, verified=False)
    with pytest.raises(DomainError, match="на проверке"):
        await make_shift(services)


async def test_worker_cannot_publish(services):
    from tests.factories import make_worker

    await make_worker(services, user_id=200)
    with pytest.raises(DomainError):
        await make_shift(services)


@pytest.mark.parametrize("kwargs, message", [
    (dict(start=NOW + timedelta(minutes=30)), "через час"),
    (dict(start=NOW + timedelta(days=61)), "60 дней"),
    (dict(hours=20), "от 1 до 16"),
    (dict(pay=100), "Оплата"),
    (dict(slots=0), "мест"),
    (dict(coords=(48.015, 37.802)), "далеко"),  # Донецк вместо Симферополя
    (dict(category="space"), "категория"),
])
async def test_shift_validation(services, kwargs, message):
    await make_employer(services)
    with pytest.raises(DomainError, match=message):
        await make_shift(services, **kwargs)


async def test_list_open_filters_and_orders(services):
    await make_employer(services)
    later = await make_shift(services, start=NOW + timedelta(days=3))
    sooner = await make_shift(services, start=NOW + timedelta(days=1))
    await make_shift(services, city="Мариуполь", coords=(47.097, 37.543))
    await make_shift(services, category="food", title="Официант")
    shifts = await services.shifts.list_open("Симферополь")
    # ближайшие первыми; при одинаковом начале — по порядку публикации
    assert [s.id for s in shifts] == [sooner.id, 4, later.id]
    assert {s.city for s in shifts} == {"Симферополь"}
    food = await services.shifts.list_open("Симферополь", category="food")
    assert [s.title for s in food] == ["Официант"]
    assert later.id in [s.id for s in shifts]
    mariupol = await services.shifts.list_open("Мариуполь")
    assert len(mariupol) == 1 and mariupol[0].region == "ДНР"


async def test_past_shifts_hidden_from_search(services, clock):
    await make_employer(services)
    await make_shift(services, start=NOW + timedelta(hours=2))
    clock.set(NOW + timedelta(hours=3))
    assert await services.shifts.list_open("Симферополь") == []
