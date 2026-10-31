"""Регионы и города, в которых работает сервис."""
from __future__ import annotations

REGIONS: dict[str, tuple[str, ...]] = {
    "Крым": ("Симферополь", "Севастополь", "Ялта", "Евпатория", "Феодосия", "Керчь", "Алушта", "Судак"),
    "ДНР": ("Донецк", "Мариуполь", "Макеевка", "Горловка", "Енакиево", "Харцызск"),
    "ЛНР": ("Луганск", "Алчевск", "Северодонецк", "Лисичанск", "Стаханов", "Краснодон"),
}


def region_of(city: str) -> str | None:
    for region, cities in REGIONS.items():
        if city in cities:
            return region
    return None


def is_supported_city(city: str) -> bool:
    return region_of(city) is not None


def all_cities() -> list[str]:
    return [city for cities in REGIONS.values() for city in cities]
