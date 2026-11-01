"""Взаимные оценки исполнителя и работодателя после подтверждённой смены."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from ..clock import Clock
from ..config import Settings
from ..db import Database
from ..models import Shift
from .bookings import BookingService
from .errors import ConflictError, DomainError, NotFoundError
from .shifts import ShiftService


@dataclass(frozen=True)
class RatingResult:
    booking_id: int
    from_id: int
    to_id: int
    score: int
    shift: Shift


class RatingService:
    def __init__(self, db: Database, clock: Clock, settings: Settings,
                 shifts: ShiftService, bookings: BookingService) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings
        self.shifts = shifts
        self.bookings = bookings

    async def rate(self, from_id: int, booking_id: int, score: int) -> RatingResult:
        if not 1 <= score <= 5:
            raise DomainError("Оценка — от 1 до 5.")
        booking = await self.bookings.get(booking_id)
        shift = await self.shifts.get(booking.shift_id) if booking else None
        if booking is None or shift is None or from_id not in (booking.worker_id, shift.employer_id):
            raise NotFoundError("Запись не найдена.")  # не раскрываем чужие записи
        if booking.status != "completed":
            raise ConflictError("Оценить можно только подтверждённую смену.")
        if self.clock.now() > shift.ends_at + timedelta(days=self.settings.rating_window_days):
            raise DomainError("Срок для оценки этой смены истёк.")
        to_id = shift.employer_id if from_id == booking.worker_id else booking.worker_id
        # UNIQUE(booking_id, from_id) не даёт оценить дважды; рейтинг обновляет триггер.
        changed = await self.db.execute_rowcount(
            "INSERT OR IGNORE INTO ratings (booking_id, from_id, to_id, score, created_at) VALUES (?, ?, ?, ?, ?)",
            (booking.id, from_id, to_id, score, self.clock.now().isoformat()),
        )
        if changed != 1:
            raise ConflictError("Вы уже оценили эту смену.")
        return RatingResult(booking.id, from_id, to_id, score, shift)

    async def has_rated(self, from_id: int, booking_id: int) -> bool:
        row = await self.db.fetchone("SELECT 1 FROM ratings WHERE booking_id = ? AND from_id = ?", (booking_id, from_id))
        return row is not None
