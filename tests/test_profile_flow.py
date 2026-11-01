from datetime import timedelta

from smena_bot.bot import keyboards as kb
from smena_bot.bot.handlers.profile import ProfileCb
from tests.conftest import NOW
from tests.factories import make_employer, make_shift, make_worker

WORKER, EMPLOYER = 100, 200


async def test_change_city(harness):
    h = harness
    await make_worker(h.services, user_id=WORKER)
    await h.send(WORKER, kb.BTN_PROFILE)
    assert "Симферополь" in h.last_text(WORKER)
    await h.click(WORKER, "Сменить город")
    await h.click(WORKER, "ДНР")
    await h.click(WORKER, "Мариуполь")
    assert "Ваш город: Мариуполь (ДНР)" in h.last_text(WORKER)
    assert (await h.services.users.get(WORKER)).city == "Мариуполь"


async def test_forged_city_rejected(harness):
    h = harness
    await make_worker(h.services, user_id=WORKER)
    await h.press(WORKER, kb.CityCb(scope="prof", city="Москва").pack())
    assert any("только в Крыму" in a for a in h.alerts())
    assert (await h.services.users.get(WORKER)).city == "Симферополь"


async def test_toggle_notifications(harness):
    h = harness
    await make_worker(h.services, user_id=WORKER)
    await h.send(WORKER, kb.BTN_PROFILE)
    await h.click(WORKER, "Выключить уведомления")
    assert not (await h.services.users.get(WORKER)).notify_new
    assert "Уведомления выключены" in h.alerts()
    await h.click(WORKER, "Включить уведомления")
    assert (await h.services.users.get(WORKER)).notify_new


async def test_history(harness):
    h = harness
    await make_employer(h.services)
    await make_worker(h.services, user_id=WORKER)
    await h.send(WORKER, kb.BTN_PROFILE)
    await h.click(WORKER, "История смен")
    assert "История пуста" in h.last_text(WORKER)
    shift = await make_shift(h.services, start=NOW + timedelta(days=2), title="Промоутер")
    booking = await h.services.bookings.book(WORKER, shift.id)
    await h.services.bookings.cancel_by_worker(WORKER, booking.id)
    await h.click(WORKER, "История смен")
    assert "Промоутер" in h.last_text(WORKER) and "отменена вами" in h.last_text(WORKER)


async def test_employer_profile_has_only_delete(harness):
    h = harness
    await make_employer(h.services)
    await h.send(EMPLOYER, kb.BTN_PROFILE)
    assert "ООО Ромашка" in h.last_text(EMPLOYER)
    h.button_data(EMPLOYER, "Удалить аккаунт")
    await h.press(EMPLOYER, ProfileCb(action="history").pack())
    assert "Недоступно для компаний" in h.alerts()


async def test_delete_requires_confirmation(harness):
    h = harness
    await make_worker(h.services, user_id=WORKER)
    await h.send(WORKER, kb.BTN_PROFILE)
    await h.click(WORKER, "Удалить аккаунт")
    await h.click(WORKER, "Нет")
    assert await h.services.users.get(WORKER) is not None
    await h.send(WORKER, "/delete_me")
    await h.click(WORKER, "Да, удалить")
    assert await h.services.users.get(WORKER) is None


async def test_delete_blocked_with_active_booking(harness):
    h = harness
    await make_employer(h.services)
    await make_worker(h.services, user_id=WORKER)
    shift = await make_shift(h.services)
    await h.services.bookings.book(WORKER, shift.id)
    await h.send(WORKER, "/delete_me")
    await h.click(WORKER, "Да, удалить")
    assert any("активные смены" in a for a in h.alerts())
    assert await h.services.users.get(WORKER) is not None
