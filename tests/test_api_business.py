"""Бизнес-модель через API и бот: тарифы, своя команда, уровни, расчёт цены смены."""
from datetime import timedelta

import pytest

from smena_bot.bot.handlers.team import TariffCb
from smena_bot.services.wallet import credit_balance
from tests.conftest import NOW
from tests.factories import make_employer, make_shift, make_worker

EMPLOYER, WORKER = 200, 100


@pytest.fixture
async def world(api):
    services = api.context.services
    await make_employer(services, user_id=EMPLOYER)
    await make_worker(services, user_id=WORKER)
    tokens = {uid: await api.login(uid) for uid in (EMPLOYER, WORKER)}
    return api, services, tokens


async def test_tariffs_api(world):
    api, services, tokens = world
    status, body, _ = await api.get("/api/v1/tariffs", token=tokens[EMPLOYER])
    assert status == 200
    data = body["data"]
    assert data["enabled"] and data["vat_pct"] == 22 and data["current"]["tariff"] == "start"
    assert [t["code"] for t in data["tariffs"]] == ["start", "business", "network"]
    assert data["tariffs"][1]["monthly_with_vat"] == 5978 and data["extras"]["urgent_fee"] == 199
    status, _, _ = await api.get("/api/v1/tariffs", token=tokens[WORKER])
    assert status == 403
    status, body, _ = await api.post("/api/v1/tariffs/preview", {"tariff": "business", "points": 2},
                                     token=tokens[EMPLOYER])
    assert status == 200 and body["data"]["charge"] == 2 * 5978
    status, body, _ = await api.post("/api/v1/tariff", {"tariff": "business"}, token=tokens[EMPLOYER])
    assert status == 409 and "Пополните баланс" in body["error"]["message"]
    await credit_balance(services.db, NOW.isoformat(), EMPLOYER, 10_000, kind="topup")
    status, body, _ = await api.post("/api/v1/tariff", {"tariff": "business"}, token=tokens[EMPLOYER])
    assert status == 200 and body["data"]["charged"] == 5978 and body["data"]["balance"] == 10_000 - 5978
    assert body["data"]["current"]["title"] == "Бизнес" and body["data"]["current"]["until"]
    status, body, _ = await api.post("/api/v1/tariff", {"tariff": "nope"}, token=tokens[EMPLOYER])
    assert status == 422
    status, body, _ = await api.get("/api/v1/meta")
    assert body["data"]["pricing"]["mode"] == "tariffs" and len(body["data"]["pricing"]["tariffs"]) == 3


async def test_quote_endpoint(world):
    api, _, tokens = world
    status, body, _ = await api.post("/api/v1/shifts/quote", {"pay": 3000, "slots": 2, "guarantee": True,
                                                              "urgent": True, "insurance": True},
                                     token=tokens[EMPLOYER])
    assert status == 200
    b = body["data"]["breakdown"]
    assert (b["commission"], b["guarantee"], b["urgent"], b["insurance"], b["vat"], b["total"]) == \
        (900, 300, 199, 58, 321, 7778)
    status, body, _ = await api.post("/api/v1/shifts/quote", {"pay": 3000, "slots": 2, "audience": "team"},
                                     token=tokens[EMPLOYER])
    assert body["data"]["breakdown"]["team_only"] and body["data"]["breakdown"]["commission"] == 360
    status, _, _ = await api.post("/api/v1/shifts/quote", {"pay": 3000, "slots": 2, "audience": "vip"},
                                  token=tokens[EMPLOYER])
    assert status == 422


async def test_team_api(world):
    api, services, tokens = world
    status, body, _ = await api.get("/api/v1/team", token=tokens[EMPLOYER])
    assert status == 200 and body["data"]["members"] == [] and body["data"]["team_pct"] == 6
    code = body["data"]["code"]
    assert body["data"]["invite_url"].endswith(code)
    status, body, _ = await api.post("/api/v1/teams/join", {"code": "WRONG123"}, token=tokens[WORKER])
    assert status == 404
    status, body, _ = await api.post("/api/v1/teams/join", {"code": code}, token=tokens[WORKER])
    assert status == 200 and body["data"]["source"] == "invite" and len(body["data"]["teams"]) == 1
    assert "team_joined" in api.notifier.names()
    status, body, _ = await api.get("/api/v1/team", token=tokens[EMPLOYER])
    [member] = body["data"]["members"]
    assert member["worker"]["id"] == WORKER and member["team_rate"] and member["hire_fee"] == 18_300
    assert member["worker"]["level"] == "new"
    status, body, _ = await api.post(f"/api/v1/team/{WORKER}/hire", {"message": "Ждём"}, token=tokens[EMPLOYER])
    assert status == 409
    await credit_balance(services.db, NOW.isoformat(), EMPLOYER, 20_000, kind="topup")
    status, body, _ = await api.post(f"/api/v1/team/{WORKER}/hire", {"message": "Ждём"}, token=tokens[EMPLOYER])
    assert status == 200 and body["data"]["status"] == "pending" and body["data"]["fee"] == 18_300
    offer_id = body["data"]["id"]
    status, body, _ = await api.get("/api/v1/hire-offers", token=tokens[WORKER])
    assert [o["id"] for o in body["data"]] == [offer_id] and body["data"][0]["message"] == "Ждём"
    status, body, _ = await api.post(f"/api/v1/hire-offers/{offer_id}/decline", token=tokens[WORKER])
    assert status == 200 and body["data"]["status"] == "declined"
    status, body, _ = await api.get("/api/v1/me/level", token=tokens[WORKER])
    assert status == 200 and body["data"]["code"] == "new" and body["data"]["hint"]
    status, body, _ = await api.get("/api/v1/teams", token=tokens[WORKER])
    assert body["data"][0]["employer"]["id"] == EMPLOYER
    status, body, _ = await api.delete(f"/api/v1/teams/{EMPLOYER}", token=tokens[WORKER])
    assert status == 200 and body["data"] == []
    status, body, _ = await api.delete(f"/api/v1/team/{WORKER}", token=tokens[EMPLOYER])
    assert status == 404


async def test_profile_instant_payouts_and_level(world):
    api, _, tokens = world
    status, body, _ = await api.patch("/api/v1/me", {"instant_payouts": True}, token=tokens[WORKER])
    assert status == 200
    status, body, _ = await api.get("/api/v1/me", token=tokens[WORKER])
    profile = body["data"]["profile"]
    assert profile["instant_payouts"] is True and profile["level"]["code"] == "new"
    status, body, _ = await api.get("/api/v1/me", token=tokens[EMPLOYER])
    assert body["data"]["profile"]["tariff"]["tariff"] == "start"


async def test_team_only_shift_is_hidden_from_strangers(world):
    api, services, tokens = world
    status, body, _ = await api.post("/api/v1/shifts", _form(audience="team"), token=tokens[EMPLOYER])
    assert status == 201 and body["data"]["audience"] == "team"
    shift_id = body["data"]["id"]
    status, _, _ = await api.get(f"/api/v1/shifts/{shift_id}", token=tokens[WORKER])
    assert status == 404
    await services.team.join(WORKER, await services.team.code(EMPLOYER))
    status, body, _ = await api.get(f"/api/v1/shifts/{shift_id}", token=tokens[WORKER])
    assert status == 200


def _form(**kw):
    from tests.factories import SIMF

    start = NOW + timedelta(days=1)
    data = {"title": "Сборщик заказов", "category": "warehouse", "city": "Симферополь",
            "address": "ул. Киевская, 1", "lat": SIMF[0], "lon": SIMF[1],
            "starts_at": start.isoformat(), "ends_at": (start + timedelta(hours=8)).isoformat(),
            "pay": 2500, "slots": 2}
    data.update(kw)
    return data


# --- бот ------------------------------------------------------------------------------------
async def test_bot_tariff_and_team(harness, services):
    await make_employer(services, user_id=EMPLOYER)
    await make_worker(services, user_id=WORKER)
    await harness.send(EMPLOYER, "/tariff")
    assert "Тариф: Старт" in harness.last_text(EMPLOYER) and "Бизнес" in harness.last_text(EMPLOYER)
    await harness.press(EMPLOYER, TariffCb(code="business", points=1).pack())
    assert "Перейти на «Бизнес»" in harness.last_text(EMPLOYER) and "5 978" in harness.last_text(EMPLOYER)
    await harness.press(EMPLOYER, TariffCb(code="business", points=1, confirm=True).pack())
    assert any("Пополните баланс" in a for a in harness.alerts())
    await harness.send(EMPLOYER, "/team")
    code = await services.team.code(EMPLOYER)
    assert code in harness.last_text(EMPLOYER) and "Пока никого" in harness.last_text(EMPLOYER)
    await harness.send(WORKER, "/join")
    assert "/join ABCD2345" in harness.last_text(WORKER)
    await harness.send(WORKER, f"/start team_{code}")
    assert "Вы в команде" in harness.last_text(WORKER)
    assert await services.team.is_member(EMPLOYER, WORKER)
    assert any("Иван Петров" in t for t in harness.texts_to(EMPLOYER))
    await harness.send(WORKER, "/team")
    assert "Мои команды" in harness.last_text(WORKER) and "Уровень" in harness.last_text(WORKER)
    await harness.send(WORKER, "/tariff")
    assert "Исполнителям сервис бесплатен" in harness.last_text(WORKER)


async def test_bot_shift_card_badges(services):
    from dataclasses import replace

    from smena_bot.bot import texts

    await make_employer(services, user_id=EMPLOYER)
    shift = await make_shift(services)
    assert texts.shift_badges(shift) == ""
    marked = replace(shift, urgent=True, guarantee=True, audience="team")
    assert texts.shift_badges(marked) == "🔥 Срочно · 👥 Для своей команды · 🛟 Гарантия выхода"
    assert "🔥 Срочно" in texts.shift_card(marked)
