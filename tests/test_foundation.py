import pytest

from smena_bot.categories import CATEGORIES, category_title
from smena_bot.config import Settings
from smena_bot.regions import all_cities, is_supported_city, region_of


def test_regions_cover_requested_areas():
    assert region_of("Симферополь") == "Крым"
    assert region_of("Севастополь") == "Крым"
    assert region_of("Донецк") == "ДНР"
    assert region_of("Мариуполь") == "ДНР"
    assert region_of("Луганск") == "ЛНР"


def test_unsupported_city_is_rejected():
    assert not is_supported_city("Москва")
    assert region_of("Москва") is None


def test_cities_are_unique():
    cities = all_cities()
    assert len(cities) == len(set(cities))


def test_category_title_fallback():
    assert "warehouse" in CATEGORIES
    assert category_title("unknown") == "unknown"


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "1:x")
    monkeypatch.setenv("ADMIN_IDS", "1, 2")
    settings = Settings.from_env()
    assert settings.admin_ids == {1, 2}


def test_settings_require_token(monkeypatch):
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    with pytest.raises(RuntimeError):
        Settings.from_env()


def test_settings_reject_bad_admin_ids(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "1:x")
    monkeypatch.setenv("ADMIN_IDS", "abc")
    with pytest.raises(RuntimeError):
        Settings.from_env()


async def test_schema_created(db):
    rows = await db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")
    names = {r["name"] for r in rows}
    assert {"users", "shifts", "bookings", "payouts", "ratings"} <= names
