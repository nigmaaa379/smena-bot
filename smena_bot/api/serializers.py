"""Преобразование доменных объектов в JSON. Наружу — только то, что нужно экрану."""
from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo


def iso(value: datetime | None, tz: ZoneInfo) -> str | None:
    """В базе — наивное время МСК; в API — ISO 8601 с явным смещением."""
    return value.replace(tzinfo=tz).isoformat() if value else None


def iso_date(value: str | date | None) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) else value.isoformat()
