"""Админ-статистика, антифлуд, обработка ошибок, конфигурация и запуск."""

import pytest

from smena_bot.__main__ import ADMIN_COMMANDS, USER_COMMANDS, set_commands
from smena_bot.bot import keyboards as kb
from smena_bot.bot.app import build_dispatcher
from smena_bot.bot.middlewares import ThrottlingMiddleware
from smena_bot.config import Settings
from tests.factories import make_employer, make_worker
from tests.test_payouts import complete_shift

WORKER, ADMIN = 1, 999


async def test_stats(harness, clock):
    h = harness
    await make_employer(h.services)
    await make_employer(h.services, user_id=201, verified=False, inn="500100732259")
    await make_worker(h.services, user_id=WORKER)
    await make_worker(h.services, user_id=2, city="Донецк", phone="+79490000000")
    await complete_shift(h.services, clock, worker_id=WORKER)
    s = await h.services.stats.overview()
    assert (s.workers, s.employers, s.employers_pending) == (2, 1, 1)
    assert s.workers_by_region == {"Крым": 1, "ДНР": 1}
    assert s.bookings_30d == {"completed": 1} and s.fill_rate == 100.0
    assert s.payouts_pending == 2500
    await h.send(WORKER, "/stats")
    assert "Статистика" not in h.last_text(WORKER)
    await h.send(ADMIN, "/stats")
    text = h.last_text(ADMIN)
    assert "Исполнителей: 2" in text and "Выходимость: 100.0%" in text and "2 500 ₽" in text


async def test_admin_help_only_for_admin(harness):
    await harness.send(WORKER, "/admin")
    assert harness.last_text(WORKER) == ""
    await harness.send(ADMIN, "/admin")
    assert "/payouts_csv" in harness.last_text(ADMIN) and "/control" in harness.last_text(ADMIN)


async def test_control_command(harness, clock):
    h = harness
    await make_employer(h.services)
    await h.services.db.execute("INSERT INTO balances (user_id, available, updated_at) VALUES (200, 100, ?)",
                                (clock.now().isoformat(),))
    await h.send(WORKER, "/control")
    assert h.last_text(WORKER) == ""
    await h.send(ADMIN, "/control")
    text = h.last_text(ADMIN)
    assert "Центр контроля" in text and "Открыто: 0" in text and "нет ✅" in text
    assert "http://testserver/admin" in text
    await h.send(ADMIN, "/control run")
    texts = h.texts_to(ADMIN)
    assert "Проверка завершена: новых 1" in texts[-2]
    assert "Открыто: 1" in texts[-1] and "баланс" in texts[-1] and "Последняя проверка" in texts[-1]


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_throttling_window():
    clock = FakeClock()
    mw = ThrottlingMiddleware(limit=3, window_s=10, clock=clock)
    assert [mw._allowed(1) for _ in range(4)] == [True, True, True, False]
    assert mw._allowed(2)  # другие пользователи не страдают
    clock.t = 10.5
    assert mw._allowed(1)


async def test_throttling_in_dispatcher(harness, monkeypatch):
    h = harness
    h.dp = build_dispatcher(h.services, throttle_limit=3, throttle_window_s=60)
    for _ in range(6):
        await h.send(WORKER, "/help")
    texts = h.texts_to(WORKER)
    assert sum("Как это работает" in t for t in texts) == 3
    assert sum("Слишком много запросов" in t for t in texts) == 1  # предупреждаем один раз
    for _ in range(6):
        await h.send(ADMIN, "/help")  # админы не ограничены
    assert sum("Как это работает" in t for t in h.texts_to(ADMIN)) == 6


async def test_unhandled_error_is_hidden_from_user(harness, monkeypatch):
    h = harness
    await make_worker(h.services, user_id=WORKER)

    async def boom(*a, **kw):
        raise RuntimeError("secret internal detail")

    monkeypatch.setattr(h.services.bookings, "list_for_worker", boom)
    await h.send(WORKER, kb.BTN_MY_SHIFTS)
    assert "Что-то пошло не так" in h.last_text(WORKER)
    assert not any("secret" in t for t in h.texts_to(WORKER))


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "1:abc")
    monkeypatch.setenv("ADMIN_IDS", "1, 2")
    monkeypatch.setenv("FREE_CANCEL_HOURS", "6")
    monkeypatch.setenv("CHECKIN_RADIUS_M", "500")
    s = Settings.from_env()
    assert s.admin_ids == frozenset({1, 2}) and s.free_cancel_hours == 6 and s.checkin_radius_m == 500
    assert s.max_strikes == 3
    monkeypatch.setenv("MAX_STRIKES", "-1")
    with pytest.raises(RuntimeError, match="MAX_STRIKES"):
        Settings.from_env()


def test_settings_require_token(monkeypatch):
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="BOT_TOKEN"):
        Settings.from_env()
    monkeypatch.setenv("BOT_TOKEN", "1:abc")
    monkeypatch.setenv("ADMIN_IDS", "abc")
    with pytest.raises(RuntimeError, match="ADMIN_IDS"):
        Settings.from_env()


async def test_set_commands(harness):
    await set_commands(harness.bot, harness.services.settings)
    calls = [r for r in harness.session.requests if type(r).__name__ == "SetMyCommands"]
    assert [len(c.commands) for c in calls] == [len(USER_COMMANDS), len(ADMIN_COMMANDS)]
    assert calls[1].scope.chat_id == ADMIN
