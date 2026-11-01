"""Каркас REST API: формат ответов, ошибки, заголовки безопасности, лимиты, разбор полей."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web

from smena_bot.api.app import create_app
from smena_bot.api.context import ApiContext
from smena_bot.api.parsing import Fields
from smena_bot.api.ratelimit import RateLimiter
from smena_bot.api.responses import ApiError
from smena_bot.services.errors import ConflictError, DomainError, NotFoundError, PermissionDeniedError
from tests.api_client import ApiClient


async def test_health_uses_data_envelope_and_security_headers(api):
    status, body, headers = await api.get("/api/v1/health")
    assert status == 200
    assert body == {"data": {"status": "ok"}}
    assert headers["Cache-Control"] == "no-store"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Server"] == "smena"
    assert int(headers["X-RateLimit-Remaining"]) < int(headers["X-RateLimit-Limit"])


async def test_meta_lists_regions_categories_and_rules(api, settings):
    status, body, _ = await api.get("/api/v1/meta")
    data = body["data"]
    assert status == 200
    assert [r["name"] for r in data["regions"]] == ["Крым", "ДНР", "ЛНР"]
    assert sum(len(r["cities"]) for r in data["regions"]) == 20
    mariupol = next(c for r in data["regions"] for c in r["cities"] if c["name"] == "Мариуполь")
    assert mariupol == {"name": "Мариуполь", "lat": 47.097, "lon": 37.543}
    titles = {c["code"]: c["title"] for c in data["categories"]}
    assert titles["warehouse"] == "Склад и сборка заказов"  # без эмодзи — иконки рисует приложение
    assert data["rules"]["free_cancel_hours"] == settings.free_cancel_hours
    assert data["rules"]["min_pay"] == 300 and data["rules"]["max_slots"] == 100
    assert data["bot_username"] == "smena_test_bot"


async def test_unknown_route_and_wrong_method_use_error_envelope(api):
    status, body, _ = await api.get("/api/v1/nope")
    assert status == 404 and body["error"]["code"] == "not_found"
    status, body, headers = await api.post("/api/v1/health")
    assert status == 405 and body["error"]["code"] == "method_not_allowed"
    assert "GET" in headers["Allow"]


async def _app_raising(services, exc: Exception) -> ApiClient:
    app = create_app(services)

    async def boom(request):
        raise exc

    app.router.add_get("/api/v1/boom", boom)
    return await ApiClient.start(services, app=app)


@pytest.mark.parametrize("exc, status, code", [
    (NotFoundError("Смена не найдена."), 404, "not_found"),
    (PermissionDeniedError("Нет прав."), 403, "forbidden"),
    (ConflictError("Мест нет."), 409, "conflict"),
    (DomainError("Оплата за смену — от 300 до 50000 ₽."), 422, "rule_violation"),
])
async def test_domain_errors_map_to_http_statuses(services, exc, status, code):
    client = await _app_raising(services, exc)
    try:
        got_status, body, _ = await client.get("/api/v1/boom")
    finally:
        await client.close()
    assert got_status == status
    assert body == {"error": {"code": code, "message": exc.message}}


async def test_unexpected_error_hides_internals(services, caplog):
    client = await _app_raising(services, RuntimeError("SELECT * FROM users -- secret"))
    try:
        status, body, _ = await client.get("/api/v1/boom")
    finally:
        await client.close()
    assert status == 500
    assert body["error"]["code"] == "internal_error"
    assert "SELECT" not in body["error"]["message"]
    assert "unhandled API error" in caplog.text


async def test_rate_limit_returns_429_with_retry_after(services):
    context = ApiContext(services, limiter=RateLimiter(2))
    client = await ApiClient.start(services, app=create_app(services, context=context))
    try:
        statuses = [(await client.get("/api/v1/health"))[0] for _ in range(3)]
        status, body, headers = await client.get("/api/v1/health")
    finally:
        await client.close()
    assert statuses == [200, 200, 429]
    assert status == 429 and body["error"]["code"] == "rate_limited"
    assert int(headers["Retry-After"]) >= 1


def test_rate_limiter_window_resets():
    now = [0.0]
    limiter = RateLimiter(2, window_s=60, clock=lambda: now[0])
    assert [limiter.hit("a").allowed for _ in range(3)] == [True, True, False]
    assert limiter.hit("b").allowed  # ключи независимы
    now[0] = 61
    decision = limiter.hit("a")
    assert decision.allowed and decision.remaining == 1


def test_fields_collects_all_errors():
    fields = Fields({"title": "  ", "pay": "100", "slots": True, "lat": float("nan"), "notify": "yes"})
    fields.string("title")
    fields.integer("pay", min_value=300, max_value=50_000)
    fields.integer("slots", min_value=1, max_value=100)
    fields.number("lat", min_value=-90, max_value=90)
    fields.boolean("notify")
    fields.string("address")
    with pytest.raises(ApiError) as info:
        fields.check()
    assert info.value.status == 422
    assert [d["field"] for d in info.value.details] == ["title", "pay", "slots", "lat", "notify", "address"]


def test_fields_datetime_converts_offset_to_service_timezone():
    tz = ZoneInfo("Europe/Moscow")
    fields = Fields({"utc": "2027-06-02T06:00:00Z", "local": "2027-06-02T09:30:45", "bad": "завтра"})
    assert fields.datetime_local("utc", tz) == datetime(2027, 6, 2, 9, 0)
    assert fields.datetime_local("local", tz) == datetime(2027, 6, 2, 9, 30)
    assert fields.datetime_local("bad", tz) is None
    assert fields.errors == [{"field": "bad", "message": "Дата и время в формате ISO 8601."}]


def test_api_error_response_carries_headers():
    response = ApiError(401, "unauthorized", "Войдите.", headers={"WWW-Authenticate": "Bearer"}).response()
    assert isinstance(response, web.Response)
    assert response.status == 401 and response.headers["WWW-Authenticate"] == "Bearer"
