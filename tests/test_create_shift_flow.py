from smena_bot.bot import keyboards as kb
from smena_bot.bot.handlers import notifications
from tests.factories import make_employer, make_worker

EMPLOYER = 200


async def walk_creation(h, *, location=(44.95, 34.10)):
    await h.send(EMPLOYER, kb.BTN_CREATE_SHIFT)
    await h.send(EMPLOYER, "Сборщик заказов")
    await h.click(EMPLOYER, "Склад")
    await h.send(EMPLOYER, "завтра")
    await h.send(EMPLOYER, "08:00-20:00")
    await h.send(EMPLOYER, "3 000")
    await h.send(EMPLOYER, "5")
    await h.send(EMPLOYER, "ул. Генерала Васильева, 44, склад №3")
    await h.send_location(EMPLOYER, *location)


async def test_employer_publishes_shift_and_workers_notified(harness):
    h = harness
    await make_employer(h.services)
    await make_worker(h.services, user_id=1)
    await make_worker(h.services, user_id=2, city="Донецк")
    await walk_creation(h)
    await h.send(EMPLOYER, "Перчатки выдаём. Обед за счёт компании.")
    assert "Проверьте смену" in h.last_text(EMPLOYER)
    await h.click(EMPLOYER, "Опубликовать")
    await notifications.drain()
    shifts = await h.services.shifts.list_open("Симферополь")
    assert len(shifts) == 1
    shift = shifts[0]
    assert (shift.pay, shift.slots, shift.hours) == (3000, 5, 12)
    assert shift.description.startswith("Перчатки")
    assert "Новая смена" in h.last_text(1)            # подписчик в Симферополе
    assert h.texts_to(2) == []                         # Донецк — не получил


async def test_unverified_employer_blocked_from_creation(harness):
    await make_employer(harness.services, verified=False)
    await harness.send(EMPLOYER, kb.BTN_CREATE_SHIFT)
    assert "на проверке" in harness.last_text(EMPLOYER)


async def test_wrong_inputs_reprompted(harness):
    h = harness
    await make_employer(h.services)
    await h.send(EMPLOYER, kb.BTN_CREATE_SHIFT)
    await h.send(EMPLOYER, "ок")
    assert "от 3 до 100" in h.last_text(EMPLOYER)
    await h.send(EMPLOYER, "Официант")
    await h.click(EMPLOYER, "Кафе")
    await h.send(EMPLOYER, "вчера")
    assert "ДД.ММ" in h.last_text(EMPLOYER)
    await h.send(EMPLOYER, "сегодня")
    await h.send(EMPLOYER, "09:15-10:00")  # NOW = 09:00 → меньше часа до начала
    assert "через час" in h.last_text(EMPLOYER)
    await h.send(EMPLOYER, "18:00-23:00")
    await h.send(EMPLOYER, "50")
    assert "Оплата" in h.last_text(EMPLOYER)
    await h.send(EMPLOYER, "2000")
    await h.send(EMPLOYER, "2")
    await h.send(EMPLOYER, "ул. Пушкина, 10")
    await h.send(EMPLOYER, "ул. Пушкина, 10")  # текст вместо геопозиции
    assert "геопозиция" in h.last_text(EMPLOYER)
    await h.send_location(EMPLOYER, 48.015, 37.802)  # Донецк, а компания в Симферополе
    assert "далеко" in h.last_text(EMPLOYER)
    await h.send_location(EMPLOYER, 44.95, 34.10)
    await h.send(EMPLOYER, "-")
    await h.click(EMPLOYER, "Опубликовать")
    shift = (await h.services.shifts.list_open("Симферополь"))[0]
    assert shift.description == "" and shift.category == "food"


async def test_cancel_publication(harness):
    h = harness
    await make_employer(h.services)
    await walk_creation(h)
    await h.send(EMPLOYER, "-")
    await h.click(EMPLOYER, "Отменить")
    assert await h.services.shifts.list_open("Симферополь") == []


async def test_worker_cannot_open_creation(harness):
    await make_worker(harness.services, user_id=EMPLOYER)
    await harness.send(EMPLOYER, kb.BTN_CREATE_SHIFT)
    assert "работодателям" in harness.last_text(EMPLOYER)
