from datetime import timedelta

from smena_bot.bot import keyboards as kb
from smena_bot.regions import REGIONS
from smena_bot.categories import CATEGORIES
from tests.conftest import NOW
from tests.factories import make_employer, make_shift, make_worker

WORKER, EMPLOYER = 100, 200


def test_callback_data_fits_telegram_limit():
    # Telegram ограничивает callback_data 64 байтами — проверяем худшие случаи.
    longest_city = max((c for cs in REGIONS.values() for c in cs), key=lambda c: len(c.encode()))
    longest_cat = max(CATEGORIES, key=len)
    samples = [
        kb.SearchCb(city=longest_city, cat=longest_cat, page=999).pack(),
        kb.SearchMenuCb(city=longest_city, what="city").pack(),
        kb.CityCb(scope="srch", city=longest_city).pack(),
        kb.ShiftCb(id=10**9, page=999).pack(),
        kb.CancelBookingCb(id=10**9, confirm=True).pack(),
    ]
    assert all(len(s.encode()) <= 64 for s in samples), samples


def last_labels(h) -> list[str]:
    markup = [r for r in h.session.requests if getattr(r, "reply_markup", None) is not None][-1].reply_markup
    return [b.text for row in markup.inline_keyboard for b in row]


async def setup_world(h):
    await make_employer(h.services)
    await make_worker(h.services, user_id=WORKER)


async def test_search_book_and_see_in_my_shifts(harness):
    h = harness
    await setup_world(h)
    shift = await make_shift(h.services, title="Комплектовщик")
    await h.send(WORKER, kb.BTN_FIND)
    assert "Симферополь" in h.last_text(WORKER)
    await h.click(WORKER, "Комплектовщик")
    assert "Комплектовщик" in h.last_text(WORKER)
    assert any(type(r).__name__ == "SendLocation" for r in h.sent_to(WORKER))
    await h.click(WORKER, "Записаться")
    assert "Вы записаны" in h.last_text(WORKER)
    assert "записался" in h.last_text(EMPLOYER)
    await h.send(WORKER, kb.BTN_MY_SHIFTS)
    assert "Комплектовщик" in h.last_text(WORKER)
    # Контакты скрыты до первой совместной смены — открываются за 2 часа до начала.
    assert "+79787654321" not in h.last_text(WORKER) and "откроется за 2 часа" in h.last_text(WORKER)
    h.services.clock.advance(shift.starts_at - h.services.clock.now() - timedelta(hours=2))
    await h.send(WORKER, kb.BTN_MY_SHIFTS)
    assert "+79787654321" in h.last_text(WORKER)
    assert len(await h.services.bookings.roster(shift.id)) == 1


async def test_search_other_city_and_category(harness):
    h = harness
    await setup_world(h)
    await make_shift(h.services, city="Мариуполь", coords=(47.097, 37.543), title="Разнорабочий", category="construction")
    await make_shift(h.services, city="Мариуполь", coords=(47.097, 37.543), title="Продавец", category="retail")
    await h.send(WORKER, kb.BTN_FIND)
    assert "пока нет" in h.last_text(WORKER)  # в Симферополе смен нет
    await h.click(WORKER, "Город")
    await h.click(WORKER, "ДНР")
    await h.click(WORKER, "Мариуполь")
    assert "Мариуполь" in h.last_text(WORKER)
    labels = last_labels(h)
    assert any("Разнорабочий" in t for t in labels) and any("Продавец" in t for t in labels)
    await h.click(WORKER, "Категория")
    await h.click(WORKER, "Магазины")
    labels = last_labels(h)
    assert any("Продавец" in t for t in labels)
    assert not any("Разнорабочий" in t for t in labels)


async def test_pagination(harness):
    h = harness
    await setup_world(h)
    for i in range(8):
        await make_shift(h.services, start=NOW + timedelta(days=1, hours=i), title=f"Смена {i}", slots=1)
    await h.send(WORKER, kb.BTN_FIND)
    await h.click(WORKER, "Ещё")
    labels = last_labels(h)
    assert any("Смена 7" in t for t in labels) and not any("Смена 0" in t for t in labels)


async def test_empty_search(harness):
    await setup_world(harness)
    await harness.send(WORKER, kb.BTN_FIND)
    assert "пока нет" in harness.last_text(WORKER)


async def test_late_cancel_via_bot_warns_and_strikes(harness, clock):
    h = harness
    await setup_world(h)
    shift = await make_shift(h.services, start=NOW + timedelta(hours=5))
    await h.services.bookings.book(WORKER, shift.id)
    await h.send(WORKER, kb.BTN_MY_SHIFTS)
    await h.click(WORKER, "Отменить запись")
    assert "поздней" in h.last_text(WORKER)
    await h.click(WORKER, "Да, отменить")
    assert "штраф 1/3" in h.last_text(WORKER)
    assert (await h.services.users.get(WORKER)).strikes == 1
    assert "отменил(а) запись" in h.last_text(EMPLOYER)


async def test_cancel_keep_booking(harness):
    h = harness
    await setup_world(h)
    shift = await make_shift(h.services, start=NOW + timedelta(days=3))
    await h.services.bookings.book(WORKER, shift.id)
    await h.send(WORKER, kb.BTN_MY_SHIFTS)
    await h.click(WORKER, "Отменить запись")
    assert "поздней" not in h.last_text(WORKER)
    await h.click(WORKER, "Нет")
    assert len(await h.services.bookings.list_for_worker(WORKER)) == 1


async def test_full_shift_alert(harness):
    h = harness
    await setup_world(h)
    await make_worker(h.services, user_id=101)
    shift = await make_shift(h.services, slots=1)
    await h.send(WORKER, kb.BTN_FIND)
    await h.click(WORKER, "Сборщик")
    await h.services.bookings.book(101, shift.id)  # кто-то успел раньше
    await h.click(WORKER, "Записаться")
    assert "мест не осталось" in h.alerts()[-1]


async def test_employer_sees_roster_and_cancels_shift(harness):
    h = harness
    await setup_world(h)
    shift = await make_shift(h.services, title="Официант")
    await h.services.bookings.book(WORKER, shift.id)
    await h.send(EMPLOYER, kb.BTN_EMPLOYER_SHIFTS)
    await h.click(EMPLOYER, "Официант")
    text = h.last_text(EMPLOYER)
    assert "Иван Петров" in text and "+79781234567" not in text and "📵" in text
    await h.services.team.code(EMPLOYER)
    await h.services.team.join(WORKER, (await h.services.users.require(EMPLOYER)).team_code)
    await h.click(EMPLOYER, "Официант")
    assert "+79781234567" in h.last_text(EMPLOYER)  # своей команде — сразу
    await h.click(EMPLOYER, "Отменить смену")
    await h.click(EMPLOYER, "Да, отменить смену")
    assert "отменил смену" in h.last_text(WORKER)
    assert (await h.services.shifts.require(shift.id)).status == "cancelled"


async def test_foreign_employer_cannot_open_or_cancel(harness):
    h = harness
    await setup_world(h)
    await make_employer(h.services, user_id=201, inn="500100732259")
    shift = await make_shift(h.services)
    await h.press(201, kb.EmpShiftCb(id=shift.id).pack())
    await h.press(201, kb.CancelShiftCb(id=shift.id, confirm=True).pack())
    assert (await h.services.shifts.require(shift.id)).status == "open"
    assert all("не найдена" in a for a in h.alerts()[-2:])


async def test_broadcast_has_details_button(harness):
    from smena_bot.bot.handlers import notifications

    h = harness
    await setup_world(h)
    shift = await make_shift(h.services)
    await notifications.broadcast_new_shift(h.bot, h.services, shift)
    assert h.button_data(WORKER, "Подробнее") == kb.ShiftCb(id=shift.id).pack()
