from __future__ import annotations

from dataclasses import dataclass

from ..clock import Clock
from ..config import Settings
from ..db import Database
from .bookings import BookingService
from .shifts import ShiftService
from .users import UserService


@dataclass
class Services:
    """Все сервисы приложения — передаются в хендлеры через workflow_data."""

    db: Database
    clock: Clock
    settings: Settings
    users: UserService
    shifts: ShiftService
    bookings: BookingService

    @classmethod
    def build(cls, db: Database, clock: Clock, settings: Settings) -> "Services":
        users = UserService(db, clock, settings)
        shifts = ShiftService(db, clock, settings, users)
        bookings = BookingService(db, clock, settings, users, shifts)
        return cls(db=db, clock=clock, settings=settings, users=users, shifts=shifts, bookings=bookings)
