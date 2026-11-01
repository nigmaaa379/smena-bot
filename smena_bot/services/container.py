from __future__ import annotations

from dataclasses import dataclass

from ..clock import Clock
from ..config import Settings
from ..db import Database
from .attendance import AttendanceService
from .auth import AppAuthService
from .bookings import BookingService
from .escrow import EscrowService
from .payments import PaymentProvider, build_provider
from .payouts import PayoutService
from .ratings import RatingService
from .stats import StatsService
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
    attendance: AttendanceService
    payouts: PayoutService
    ratings: RatingService
    stats: StatsService
    auth: AppAuthService
    escrow: EscrowService

    @classmethod
    def build(cls, db: Database, clock: Clock, settings: Settings,
              provider: PaymentProvider | None = None) -> "Services":
        users = UserService(db, clock, settings)
        shifts = ShiftService(db, clock, settings, users)
        bookings = BookingService(db, clock, settings, users, shifts)
        attendance = AttendanceService(db, clock, settings, users, shifts, bookings)
        payouts = PayoutService(db, clock, settings, shifts)
        ratings = RatingService(db, clock, settings, shifts, bookings)
        if provider is None and settings.escrow_enabled:
            provider = build_provider(settings)
        escrow = EscrowService(db, clock, settings, users, shifts, bookings, provider)
        return cls(db=db, clock=clock, settings=settings, users=users, shifts=shifts,
                   bookings=bookings, attendance=attendance, payouts=payouts, ratings=ratings,
                   stats=StatsService(db, clock), auth=AppAuthService(db, clock, settings), escrow=escrow)
