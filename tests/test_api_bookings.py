"""Полный путь смены через API: запись → отметка → завершение → подтверждение → выплата → оценки."""
from datetime import timedelta

import pytest

from smena_bot.services.attendance import MAX_CODE_ATTEMPTS
from smena_bot.services.errors import DomainError, PermissionDeniedError
from tests.conftest import NOW
from tests.factories import SIMF, make_employer, make_shift, make_worker

EMPLOYER, WORKER, OTHER = 200, 100, 101


@pytest.fixture
async def world(api):
    services = api.context.services
    await make_employer(services, user_id=EMPLOYER)
    for uid in (WORKER, OTHER):
        await make_worker(services, user_id=uid)
    tokens = {uid: await api.login(uid) for uid in (EMPLOYER, WORKER, OTHER)}
    return api, services, tokens


async def test_book_shift(world):
    api, services, tokens = world
    shift = await make_shift(services, slots=1)
    status, body, _ = await api.post(f"/api/v1/shifts/{shift.id}/bookings", token=tokens[WORKER])
    assert status == 201
    booking = body["data"]
    assert booking["status"] == "booked" and booking["rated"] is False
    assert "employer_phone" not in booking and booking["contacts_open_at"]  # до первой смены скрыт
    assert booking["shift"]["free_slots"] == 0 and booking["shift"]["employer"]["name"] == "ООО Ромашка"
    assert api.notifier.names() == ["shift_booked"]
    status, body, _ = await api.post(f"/api/v1/shifts/{shift.id}/bookings", token=tokens[WORKER])
    assert status == 409 and "уже записаны" in body["error"]["message"]
    status, body, _ = await api.post(f"/api/v1/shifts/{shift.id}/bookings", token=tokens[OTHER])
    assert status == 409 and "мест не осталось" in body["error"]["message"]
    status, _, _ = await api.post(f"/api/v1/shifts/{shift.id}/bookings", token=tokens[EMPLOYER])
    assert status == 403


async def test_list_and_cancel_bookings(world):
    api, services, tokens = world
    early = await make_shift(services, start=NOW + timedelta(days=2))
    late = await make_shift(services, start=NOW + timedelta(hours=5))
    ids = {}
    for shift in (early, late):
        _, body, _ = await api.post(f"/api/v1/shifts/{shift.id}/bookings", token=tokens[WORKER])
        ids[shift.id] = body["data"]["id"]
    _, body, _ = await api.get("/api/v1/me/bookings", token=tokens[WORKER])
    assert [b["shift"]["id"] for b in body["data"]] == [late.id, early.id]  # ближайшие — первыми
    status, body, _ = await api.post(f"/api/v1/bookings/{ids[early.id]}/cancel", token=tokens[WORKER])
    assert status == 200 and body["data"]["late"] is False and body["data"]["strikes"] == 0
    status, body, _ = await api.post(f"/api/v1/bookings/{ids[late.id]}/cancel", token=tokens[WORKER])
    assert body["data"]["late"] is True and body["data"]["strikes"] == 1 and body["data"]["max_strikes"] == 3
    assert body["data"]["booking"]["status"] == "late_cancel" and "employer_phone" not in body["data"]["booking"]
    assert api.notifier.names().count("booking_cancelled") == 2
    _, body, _ = await api.get("/api/v1/me/bookings", token=tokens[WORKER])
    assert body["data"] == []
    _, body, _ = await api.get("/api/v1/me/bookings?scope=all", token=tokens[WORKER])
    assert {b["status"] for b in body["data"]} == {"cancelled", "late_cancel"}
    status, _, _ = await api.get("/api/v1/me/bookings?scope=past", token=tokens[WORKER])
    assert status == 400


async def test_cannot_touch_someone_elses_booking(world):
    api, services, tokens = world
    shift = await make_shift(services)
    _, body, _ = await api.post(f"/api/v1/shifts/{shift.id}/bookings", token=tokens[WORKER])
    booking_id = body["data"]["id"]
    for action in ("cancel", "check-out"):
        status, _, _ = await api.post(f"/api/v1/bookings/{booking_id}/{action}", token=tokens[OTHER])
        assert status == 404, action
    status, _, _ = await api.post(f"/api/v1/bookings/{booking_id}/check-in", {"code": "0000"}, token=tokens[OTHER])
    assert status == 404


async def test_full_shift_lifecycle(world, clock):
    api, services, tokens = world
    shift = await make_shift(services, pay=3000)
    _, body, _ = await api.post(f"/api/v1/shifts/{shift.id}/bookings", token=tokens[WORKER])
    booking_id = body["data"]["id"]
    path = f"/api/v1/bookings/{booking_id}"
    status, body, _ = await api.post(f"{path}/check-in", {"lat": SIMF[0], "lon": SIMF[1]}, token=tokens[WORKER])
    assert status == 422 and "Отметиться можно с" in body["error"]["message"]
    clock.set(shift.starts_at - timedelta(minutes=10))
    status, body, _ = await api.post(f"{path}/check-in", {"lat": SIMF[0] + 0.01, "lon": SIMF[1]}, token=tokens[WORKER])
    assert status == 422 and "м от объекта" in body["error"]["message"]
    status, body, _ = await api.post(f"{path}/check-in", {"lat": SIMF[0], "lon": SIMF[1] + 0.001}, token=tokens[WORKER])
    assert status == 200 and body["data"]["status"] == "checked_in" and body["data"]["checkin_at"]
    clock.set(shift.ends_at)
    status, body, _ = await api.post(f"{path}/check-out", token=tokens[WORKER])
    assert status == 200 and body["data"]["status"] == "checked_out"
    status, body, _ = await api.post(f"{path}/confirm", token=tokens[EMPLOYER])
    assert status == 200 and body["data"]["status"] == "completed" and body["data"]["rated"] is False
    assert api.notifier.names() == ["shift_booked", "checked_in", "checked_out", "booking_confirmed"]
    status, body, _ = await api.get("/api/v1/me/earnings", token=tokens[WORKER])
    assert status == 200
    earnings = body["data"]
    assert (earnings["pending"], earnings["paid"], earnings["completed"]) == (3000, 0, 1)
    assert earnings["recent"][0]["shift"]["title"] == "Сборщик заказов" and earnings["payout_phone"] == "+79781234567"
    status, body, _ = await api.post(f"{path}/ratings", {"score": 5}, token=tokens[WORKER])
    assert status == 201 and body["data"] == {"booking_id": booking_id, "score": 5}
    status, _, _ = await api.post(f"{path}/ratings", {"score": 4}, token=tokens[WORKER])
    assert status == 409
    status, _, _ = await api.post(f"{path}/ratings", {"score": 4}, token=tokens[EMPLOYER])
    assert status == 201
    status, _, _ = await api.post(f"{path}/ratings", {"score": 4}, token=tokens[OTHER])
    assert status == 404
    _, body, _ = await api.get("/api/v1/me/bookings?scope=all", token=tokens[WORKER])
    assert body["data"][0]["rated"] is True
    assert body["data"][0]["shift"]["employer"]["rating"] == 5.0
    _, body, _ = await api.get(f"/api/v1/shifts/{shift.id}/bookings", token=tokens[EMPLOYER])
    assert body["data"][0]["rated"] is True and body["data"][0]["worker"]["rating"] == 4.0


async def test_rating_validation(world):
    api, services, tokens = world
    shift = await make_shift(services)
    _, body, _ = await api.post(f"/api/v1/shifts/{shift.id}/bookings", token=tokens[WORKER])
    status, body, _ = await api.post(f"/api/v1/bookings/{body['data']['id']}/ratings", {"score": 6},
                                     token=tokens[WORKER])
    assert status == 422 and body["error"]["details"][0]["field"] == "score"


async def test_check_in_by_code_is_limited(world, clock):
    api, services, tokens = world
    shift = await make_shift(services)
    _, body, _ = await api.post(f"/api/v1/shifts/{shift.id}/bookings", token=tokens[WORKER])
    path = f"/api/v1/bookings/{body['data']['id']}/check-in"
    clock.set(shift.starts_at)
    status, body, _ = await api.post(path, {"code": "12a4"}, token=tokens[WORKER])
    assert status == 422 and body["error"]["details"][0]["field"] == "code"
    wrong = "0000" if shift.checkin_code != "0000" else "1111"
    for _ in range(MAX_CODE_ATTEMPTS):
        status, body, _ = await api.post(path, {"code": wrong}, token=tokens[WORKER])
        assert status == 422 and "Неверный код" in body["error"]["message"]
    status, body, _ = await api.post(path, {"code": shift.checkin_code}, token=tokens[WORKER])
    assert status == 403 and "Слишком много" in body["error"]["message"]
    status, body, _ = await api.post(path, {"lat": SIMF[0], "lon": SIMF[1]}, token=tokens[WORKER])
    assert status == 200  # геопозиция по-прежнему работает


async def test_check_in_by_code_succeeds(world, clock):
    api, services, tokens = world
    shift = await make_shift(services)
    booking = await services.bookings.book(WORKER, shift.id)
    clock.set(shift.starts_at + timedelta(minutes=5))
    status, body, _ = await api.post(f"/api/v1/bookings/{booking.id}/check-in", {"code": shift.checkin_code},
                                     token=tokens[WORKER])
    assert status == 200 and body["data"]["status"] == "checked_in"


async def test_code_attempt_limit_applies_to_bot_too(services, clock):
    await make_employer(services, user_id=EMPLOYER)
    await make_worker(services, user_id=WORKER)
    shift = await make_shift(services)
    booking = await services.bookings.book(WORKER, shift.id)
    clock.set(shift.starts_at)
    for _ in range(MAX_CODE_ATTEMPTS):
        with pytest.raises(DomainError, match="Неверный код"):
            await services.attendance.check_in_by_code(WORKER, booking.id, "xxxx")
    with pytest.raises(PermissionDeniedError):
        await services.attendance.check_in_by_code(WORKER, booking.id, shift.checkin_code)


async def test_employer_marks_no_show(world, clock):
    api, services, tokens = world
    shift = await make_shift(services)
    booking = await services.bookings.book(WORKER, shift.id)
    path = f"/api/v1/bookings/{booking.id}/no-show"
    clock.set(shift.starts_at + timedelta(minutes=30))
    status, body, _ = await api.post(path, token=tokens[EMPLOYER])
    assert status == 422 and "после закрытия окна" in body["error"]["message"]
    clock.set(shift.starts_at + timedelta(minutes=61))
    status, body, _ = await api.post(path, token=tokens[EMPLOYER])
    assert status == 200 and body["data"]["status"] == "no_show"
    assert (await services.users.get(WORKER)).strikes == 1
    assert api.notifier.names()[-1] == "no_show"
    status, _, _ = await api.post(path, token=tokens[WORKER])
    assert status == 403
