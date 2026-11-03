"""Смены через API: публикация, поиск, карточка, отмена, состав."""
from datetime import timedelta

import pytest

from tests.conftest import NOW
from tests.factories import SIMF, make_employer, make_shift, make_worker

EMPLOYER, WORKER, OTHER = 200, 100, 300


def form(**kw):
    start = NOW + timedelta(days=1)
    data = {"title": "Сборщик заказов", "category": "warehouse", "city": "Симферополь",
            "address": "ул. Киевская, 1", "lat": SIMF[0], "lon": SIMF[1],
            "starts_at": start.isoformat(), "ends_at": (start + timedelta(hours=8)).isoformat(),
            "pay": 2500, "slots": 2, "description": "Склад у вокзала"}
    data.update(kw)
    return data


@pytest.fixture
async def world(api):
    services = api.context.services
    await make_employer(services, user_id=EMPLOYER)
    await make_worker(services, user_id=WORKER)
    tokens = {uid: await api.login(uid) for uid in (EMPLOYER, WORKER)}
    return api, services, tokens


async def test_employer_publishes_shift(world):
    api, _, tokens = world
    status, body, _ = await api.post("/api/v1/shifts", form(), token=tokens[EMPLOYER])
    assert status == 201
    shift = body["data"]
    assert shift["region"] == "Крым" and shift["free_slots"] == 2 and shift["hours"] == 8.0
    assert shift["category_title"] == "Склад и сборка заказов"
    assert len(shift["checkin_code"]) == 4 and shift["starts_at"].endswith("+03:00")
    assert api.notifier.names() == ["shift_published"]


async def test_publish_accepts_utc_times(world):
    api, _, tokens = world
    start_utc = (NOW + timedelta(days=1)) - timedelta(hours=3)
    data = form(starts_at=start_utc.isoformat() + "Z", ends_at=(start_utc + timedelta(hours=4)).isoformat() + "Z")
    status, body, _ = await api.post("/api/v1/shifts", data, token=tokens[EMPLOYER])
    assert status == 201
    assert body["data"]["starts_at"] == (NOW + timedelta(days=1)).isoformat() + "+03:00"


async def test_publish_validation(world):
    api, _, tokens = world
    status, body, _ = await api.post("/api/v1/shifts", form(title=None, lat="44", category="space", slots=0),
                                     token=tokens[EMPLOYER])
    assert status == 422
    assert {d["field"] for d in body["error"]["details"]} == {"title", "lat", "category", "slots"}
    status, body, _ = await api.post("/api/v1/shifts", form(pay=100), token=tokens[EMPLOYER])
    assert status == 422 and body["error"]["code"] == "rule_violation" and "300" in body["error"]["message"]
    status, body, _ = await api.post("/api/v1/shifts", form(lat=45.5, lon=36.0), token=tokens[EMPLOYER])
    assert status == 422 and "далеко" in body["error"]["message"]


async def test_publish_permissions(world):
    api, services, tokens = world
    status, body, _ = await api.post("/api/v1/shifts", form(), token=tokens[WORKER])
    assert status == 403
    await make_employer(services, user_id=OTHER, verified=False)
    status, body, _ = await api.post("/api/v1/shifts", form(), token=await api.login(OTHER))
    assert status == 403 and "на проверке" in body["error"]["message"]


async def test_search_defaults_to_profile_city_and_paginates(world):
    api, services, tokens = world
    for i in range(3):
        await make_shift(services, start=NOW + timedelta(days=1, hours=i * 9))
    await make_shift(services, category="food", start=NOW + timedelta(days=3))
    await make_shift(services, city="Ялта", coords=(44.495, 34.166))
    status, body, _ = await api.get("/api/v1/shifts?limit=2", token=tokens[WORKER])
    assert status == 200
    assert len(body["data"]) == 2 and body["meta"] == {"city": "Симферополь", "limit": 2, "offset": 0, "has_more": True}
    assert body["data"][0]["employer"] == {"name": "ООО Ромашка", "rating": None, "rating_count": 0}
    assert "checkin_code" not in body["data"][0]
    _, body, _ = await api.get("/api/v1/shifts?limit=2&offset=2", token=tokens[WORKER])
    assert len(body["data"]) == 2 and body["meta"]["has_more"] is False
    _, body, _ = await api.get("/api/v1/shifts?category=food", token=tokens[WORKER])
    assert [s["category"] for s in body["data"]] == ["food"]
    _, body, _ = await api.get("/api/v1/shifts?city=Ялта", token=tokens[WORKER])
    assert [s["city"] for s in body["data"]] == ["Ялта"]


async def test_search_rejects_bad_queries(world):
    api, _, tokens = world
    for query in ("city=Москва", "category=space", "limit=500", "offset=-1"):
        status, body, _ = await api.get(f"/api/v1/shifts?{query}", token=tokens[WORKER])
        assert status == 400, query
    status, _, _ = await api.get("/api/v1/shifts")
    assert status == 401
    unregistered = await api.login(777)
    status, _, _ = await api.get("/api/v1/shifts", token=unregistered)
    assert status == 400  # город не из профиля — нужно указать явно
    status, _, _ = await api.get("/api/v1/shifts?city=Ялта", token=unregistered)
    assert status == 200


async def test_detail_shows_my_booking_and_hides_code(world):
    api, services, tokens = world
    shift = await make_shift(services)
    _, body, _ = await api.get(f"/api/v1/shifts/{shift.id}", token=tokens[WORKER])
    assert body["data"]["my_booking"] is None and "checkin_code" not in body["data"]
    await services.bookings.book(WORKER, shift.id)
    _, body, _ = await api.get(f"/api/v1/shifts/{shift.id}", token=tokens[WORKER])
    booking = body["data"]["my_booking"]
    assert booking["status"] == "booked" and "shift" not in booking
    assert booking["checkin_opens_at"] == (shift.starts_at - timedelta(minutes=30)).isoformat() + "+03:00"
    _, body, _ = await api.get(f"/api/v1/shifts/{shift.id}", token=tokens[EMPLOYER])
    assert body["data"]["checkin_code"] == shift.checkin_code
    status, _, _ = await api.get("/api/v1/shifts/99999", token=tokens[WORKER])
    assert status == 404
    status, _, _ = await api.get("/api/v1/shifts/abc", token=tokens[WORKER])
    assert status == 404


async def test_cancel_shift_notifies_booked_workers(world):
    api, services, tokens = world
    shift = await make_shift(services)
    await services.bookings.book(WORKER, shift.id)
    await make_employer(services, user_id=OTHER)
    status, _, _ = await api.post(f"/api/v1/shifts/{shift.id}/cancel", token=await api.login(OTHER))
    assert status == 404  # чужая смена неотличима от несуществующей
    status, body, _ = await api.post(f"/api/v1/shifts/{shift.id}/cancel", token=tokens[EMPLOYER])
    assert status == 200 and body["data"]["notified"] == 1 and body["data"]["shift"]["status"] == "cancelled"
    assert ("shift_cancelled", (await services.shifts.require(shift.id), [WORKER])) in api.notifier.events
    status, _, _ = await api.post(f"/api/v1/shifts/{shift.id}/cancel", token=tokens[EMPLOYER])
    assert status == 409


async def test_employer_lists_own_shifts_and_roster(world):
    api, services, tokens = world
    shift = await make_shift(services)
    await services.bookings.book(WORKER, shift.id)
    status, body, _ = await api.get("/api/v1/me/shifts", token=tokens[EMPLOYER])
    assert status == 200 and [s["id"] for s in body["data"]] == [shift.id]
    assert body["data"][0]["booked"] == 1
    status, body, _ = await api.get(f"/api/v1/shifts/{shift.id}/bookings", token=tokens[EMPLOYER])
    assert status == 200
    entry = body["data"][0]
    assert entry["status"] == "booked" and entry["rated"] is False
    assert entry["worker"]["name"] == "Иван Петров" and entry["worker"]["phone"] == ""
    assert entry["worker"]["phone_hidden"] is True and entry["worker"]["level"] == "new"
    status, _, _ = await api.get(f"/api/v1/shifts/{shift.id}/bookings", token=tokens[WORKER])
    assert status == 403
    await make_employer(services, user_id=OTHER)
    status, _, _ = await api.get(f"/api/v1/shifts/{shift.id}/bookings", token=await api.login(OTHER))
    assert status == 404
    status, _, _ = await api.get("/api/v1/me/shifts?include_past=maybe", token=tokens[EMPLOYER])
    assert status == 400
