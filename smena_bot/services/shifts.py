from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..categories import CATEGORIES
from ..clock import Clock
from ..config import Settings
from ..db import Database
from ..geo import distance_m
from ..models import Shift
from ..regions import CITY_COORDS, MAX_DISTANCE_FROM_CITY_KM, region_of
from .errors import DomainError, NotFoundError, PermissionDeniedError
from .users import UserService

MIN_LEAD = timedelta(hours=1)        # смену нельзя опубликовать менее чем за час до начала
MAX_AHEAD = timedelta(days=60)
MIN_DURATION = timedelta(hours=1)
MAX_DURATION = timedelta(hours=16)
MIN_PAY, MAX_PAY = 300, 50_000
MAX_SLOTS = 100
ACTIVE_BOOKING = "('booked', 'checked_in', 'checked_out', 'completed')"

_SELECT = f"""
SELECT s.*, (SELECT COUNT(*) FROM bookings b
             WHERE b.shift_id = s.id AND b.status IN {ACTIVE_BOOKING}) AS booked
FROM shifts s
"""


@dataclass(frozen=True)
class ShiftDraft:
    title: str
    category: str
    city: str
    address: str
    lat: float
    lon: float
    starts_at: datetime
    ends_at: datetime
    pay: int
    slots: int
    description: str = ""


class ShiftService:
    def __init__(self, db: Database, clock: Clock, settings: Settings, users: UserService) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings
        self.users = users

    # --- проверки ------------------------------------------------------------
    def validate_time(self, starts_at: datetime, ends_at: datetime) -> None:
        now = self.clock.now()
        if starts_at < now + MIN_LEAD:
            raise DomainError("Смена должна начинаться не раньше чем через час.")
        if starts_at > now + MAX_AHEAD:
            raise DomainError("Публиковать смены можно не более чем на 60 дней вперёд.")
        duration = ends_at - starts_at
        if not MIN_DURATION <= duration <= MAX_DURATION:
            raise DomainError("Длительность смены — от 1 до 16 часов.")

    @staticmethod
    def validate_location(city: str, lat: float, lon: float) -> None:
        center = CITY_COORDS.get(city)
        if center is None:
            raise DomainError("Сервис работает только в Крыму, ДНР и ЛНР.")
        if distance_m(lat, lon, *center) > MAX_DISTANCE_FROM_CITY_KM * 1000:
            raise DomainError(f"Точка на карте далеко от города {city}. Отправьте геопозицию объекта.")

    def validate(self, draft: ShiftDraft) -> None:
        if draft.category not in CATEGORIES:
            raise DomainError("Неизвестная категория.")
        if not 3 <= len(draft.title) <= 100:
            raise DomainError("Название смены — от 3 до 100 символов.")
        if not 5 <= len(draft.address) <= 200:
            raise DomainError("Адрес — от 5 до 200 символов.")
        if len(draft.description) > 1000:
            raise DomainError("Описание — не длиннее 1000 символов.")
        if not MIN_PAY <= draft.pay <= MAX_PAY:
            raise DomainError(f"Оплата за смену — от {MIN_PAY} до {MAX_PAY} ₽.")
        if not 1 <= draft.slots <= MAX_SLOTS:
            raise DomainError(f"Количество мест — от 1 до {MAX_SLOTS}.")
        self.validate_time(draft.starts_at, draft.ends_at)
        self.validate_location(draft.city, draft.lat, draft.lon)

    async def _require_active_employer(self, employer_id: int):
        employer = await self.users.require(employer_id)
        if not employer.is_employer:
            raise PermissionDeniedError("Создавать смены могут только работодатели.")
        if employer.blocked:
            raise PermissionDeniedError("Аккаунт компании заблокирован.")
        if not employer.verified:
            raise PermissionDeniedError("Компания ещё на проверке — публиковать смены пока нельзя.")
        return employer

    # --- команды -------------------------------------------------------------
    async def create(self, employer_id: int, draft: ShiftDraft) -> Shift:
        await self._require_active_employer(employer_id)
        self.validate(draft)
        shift_id = await self.db.execute(
            """INSERT INTO shifts (employer_id, title, category, region, city, address, lat, lon,
                                   starts_at, ends_at, pay, slots, description, checkin_code, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                employer_id, draft.title, draft.category, region_of(draft.city), draft.city,
                draft.address, draft.lat, draft.lon, draft.starts_at.isoformat(),
                draft.ends_at.isoformat(), draft.pay, draft.slots, draft.description,
                f"{secrets.randbelow(10_000):04d}", self.clock.now().isoformat(),
            ),
        )
        return await self.require(shift_id)

    # --- запросы -------------------------------------------------------------
    async def get(self, shift_id: int) -> Shift | None:
        row = await self.db.fetchone(_SELECT + " WHERE s.id = ?", (shift_id,))
        return Shift.from_row(row) if row else None

    async def require(self, shift_id: int) -> Shift:
        shift = await self.get(shift_id)
        if shift is None:
            raise NotFoundError("Смена не найдена.")
        return shift

    async def list_open(
        self, city: str, *, category: str | None = None, limit: int = 10, offset: int = 0
    ) -> list[Shift]:
        """Открытые будущие смены со свободными местами, ближайшие — первыми."""
        sql = _SELECT + " WHERE s.status = 'open' AND s.city = ? AND s.starts_at > ?"
        params: list = [city, self.clock.now().isoformat()]
        if self.settings.funding_required:
            sql += " AND s.funded = 1"  # безопасная сделка: в поиске только оплаченные смены
        if category:
            sql += " AND s.category = ?"
            params.append(category)
        sql = f"SELECT * FROM ({sql}) WHERE booked < slots ORDER BY starts_at, id LIMIT ? OFFSET ?"
        params += [limit, offset]
        return [Shift.from_row(r) for r in await self.db.fetchall(sql, params)]

    async def close_finished(self) -> int:
        """Закрывает прошедшие смены, по которым не осталось незавершённых записей."""
        deadline = self.clock.now() - timedelta(hours=self.settings.auto_confirm_after_h)
        return await self.db.execute_rowcount(
            """UPDATE shifts SET status = 'closed'
               WHERE status = 'open' AND ends_at <= ?
                 AND NOT EXISTS (SELECT 1 FROM bookings b WHERE b.shift_id = shifts.id
                                 AND b.status IN ('booked', 'checked_in', 'checked_out'))""",
            (deadline.isoformat(),),
        )

    async def list_for_employer(self, employer_id: int, *, include_past: bool = False) -> list[Shift]:
        sql = _SELECT + " WHERE s.employer_id = ?"
        params: list = [employer_id]
        if not include_past:
            sql += " AND s.ends_at > ? AND s.status = 'open'"
            params.append((self.clock.now() - timedelta(days=1)).isoformat())
        sql += " ORDER BY s.starts_at DESC LIMIT 30"
        return [Shift.from_row(r) for r in await self.db.fetchall(sql, params)]
