from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from ..clock import Clock
from ..config import Settings
from ..db import Database
from ..models import Booking, Shift, User
from .errors import ConflictError, DomainError, NotFoundError, PermissionDeniedError
from .shifts import ShiftService
from .tax import require_can_book
from .users import UserService

ACTIVE = ("booked", "checked_in", "checked_out")           # запись «в работе»
COUNTED = ACTIVE + ("completed",)                            # занимает место на смене
_IN_ACTIVE = "(" + ", ".join(f"'{s}'" for s in ACTIVE) + ")"
_IN_COUNTED = "(" + ", ".join(f"'{s}'" for s in COUNTED) + ")"
MIN_BOOK_BEFORE = timedelta(minutes=30)  # записаться можно не позже чем за 30 минут до начала
REPLACE_AFTER_START = timedelta(hours=2)  # гарантия выхода: замену можно взять до 2 ч после начала…
REPLACE_MIN_LEFT = timedelta(hours=1)     # …если до конца смены остаётся хотя бы час


def booking_open(shift: Shift, now) -> bool:
    """Открыта ли запись на смену. С гарантией выхода — и после начала, чтобы закрыть невыход заменой."""
    if shift.guarantee:
        return now < min(shift.starts_at + REPLACE_AFTER_START, shift.ends_at - REPLACE_MIN_LEFT)
    return shift.starts_at - now >= MIN_BOOK_BEFORE


def attendance_anchor(shift: Shift, booking: Booking):
    """От чего считать окно отметки и невыход: начало смены, а для замены, взятой после начала, — момент записи."""
    return max(shift.starts_at, booking.created_at)


@dataclass(frozen=True)
class CancelResult:
    booking: Booking
    shift: Shift
    late: bool
    worker: User


@dataclass(frozen=True)
class BookingView:
    booking: Booking
    shift: Shift


@dataclass(frozen=True)
class Roster:
    booking: Booking
    worker: User


class BookingService:
    documents = None  # DocumentService — назначается в Services.build
    team = None       # TeamService — своя команда, ранний доступ, перевод в штат

    def __init__(self, db: Database, clock: Clock, settings: Settings,
                 users: UserService, shifts: ShiftService) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings
        self.users = users
        self.shifts = shifts

    async def get(self, booking_id: int) -> Booking | None:
        row = await self.db.fetchone("SELECT * FROM bookings WHERE id = ?", (booking_id,))
        return Booking.from_row(row) if row else None

    async def require(self, booking_id: int) -> Booking:
        booking = await self.get(booking_id)
        if booking is None:
            raise NotFoundError("Запись не найдена.")
        return booking

    async def require_own(self, worker_id: int, booking_id: int) -> Booking:
        booking = await self.require(booking_id)
        if booking.worker_id != worker_id:
            raise NotFoundError("Запись не найдена.")
        return booking

    async def find_for_worker(self, worker_id: int, shift_id: int) -> Booking | None:
        """Последняя запись исполнителя на смену (в любом статусе) — для карточки смены."""
        row = await self.db.fetchone(
            "SELECT * FROM bookings WHERE worker_id = ? AND shift_id = ? ORDER BY id DESC LIMIT 1",
            (worker_id, shift_id),
        )
        return Booking.from_row(row) if row else None

    # --- запись ---------------------------------------------------------------
    async def book(self, worker_id: int, shift_id: int) -> Booking:
        worker = await self.users.require(worker_id)
        if not worker.is_worker:
            raise PermissionDeniedError("Записываться на смены могут только исполнители.")
        if worker.blocked:
            raise PermissionDeniedError("🚫 Аккаунт заблокирован за отмены или невыходы. Напишите в поддержку.")
        require_can_book(worker)
        shift = await self.shifts.require(shift_id)
        now = self.clock.now()
        if shift.status != "open":
            raise ConflictError("Смена отменена работодателем.")
        if self.settings.funding_required and not shift.funded:
            raise ConflictError("Работодатель ещё не оплатил смену — запись откроется после оплаты.")
        if not booking_open(shift, now):
            raise ConflictError("Запись на эту смену уже закрыта.")
        if shift.employer_id == worker_id:
            raise DomainError("Нельзя записаться на собственную смену.")
        if self.team is not None:
            await self.team.check_can_book(worker, shift)
        duplicate = await self.db.fetchone(
            f"SELECT 1 FROM bookings WHERE shift_id = ? AND worker_id = ? AND status IN {_IN_COUNTED}",
            (shift_id, worker_id),
        )
        if duplicate:
            raise ConflictError("Вы уже записаны на эту смену.")
        overlap = await self.db.fetchone(
            f"""SELECT s.title FROM bookings b JOIN shifts s ON s.id = b.shift_id
                WHERE b.worker_id = ? AND b.status IN {_IN_ACTIVE}
                  AND s.starts_at < ? AND s.ends_at > ?""",
            (worker_id, shift.ends_at.isoformat(), shift.starts_at.isoformat()),
        )
        if overlap:
            raise ConflictError(f"Пересекается с другой вашей сменой: «{overlap['title']}».")
        # Атомарная проверка свободных мест + вставка: защищает от гонки за последнее место.
        cur = await self.db.conn.execute(
            f"""INSERT INTO bookings (shift_id, worker_id, status, created_at)
                SELECT ?, ?, 'booked', ?
                WHERE (SELECT COUNT(*) FROM bookings WHERE shift_id = ? AND status IN {_IN_COUNTED})
                      < (SELECT slots FROM shifts WHERE id = ? AND status = 'open')""",
            (shift_id, worker_id, now.isoformat(), shift_id, shift_id),
        )
        await self.db.conn.commit()
        if cur.rowcount != 1:
            raise ConflictError("Свободных мест не осталось 😔")
        if self.documents is not None:
            await self.documents.safe(self.documents.on_booked, cur.lastrowid)
        return await self.require(cur.lastrowid)

    # --- отмены ---------------------------------------------------------------
    async def cancel_by_worker(self, worker_id: int, booking_id: int) -> CancelResult:
        booking = await self.require_own(worker_id, booking_id)
        if booking.status != "booked":
            raise ConflictError("Эту запись уже нельзя отменить.")
        shift = await self.shifts.require(booking.shift_id)
        now = self.clock.now()
        if now >= shift.starts_at:
            raise ConflictError("Смена уже началась — отменить запись нельзя.")
        late = shift.starts_at - now < timedelta(hours=self.settings.free_cancel_hours)
        status = "late_cancel" if late else "cancelled"
        changed = await self.db.execute_rowcount(
            "UPDATE bookings SET status = ?, cancelled_at = ? WHERE id = ? AND status = 'booked'",
            (status, now.isoformat(), booking_id),
        )
        if changed != 1:
            raise ConflictError("Эту запись уже нельзя отменить.")
        worker = await self.users.add_strike(worker_id) if late else await self.users.require(worker_id)
        if self.documents is not None:
            await self.documents.safe(self.documents.on_booking_cancelled, booking_id)
        return CancelResult(await self.require(booking_id), shift, late, worker)

    async def cancel_shift(self, employer_id: int, shift_id: int) -> list[int]:
        """Отмена смены работодателем. Возвращает id исполнителей, которых нужно уведомить."""
        shift = await self.shifts.require(shift_id)
        if shift.employer_id != employer_id:
            raise NotFoundError("Смена не найдена.")
        if shift.status != "open":
            raise ConflictError("Смена уже отменена или закрыта.")
        now = self.clock.now()
        if now >= shift.starts_at:
            raise ConflictError("Смена уже началась — отменить её нельзя.")
        rows = await self.db.fetchall(
            "SELECT worker_id FROM bookings WHERE shift_id = ? AND status = 'booked'", (shift_id,)
        )
        await self.db.execute("UPDATE shifts SET status = 'cancelled' WHERE id = ?", (shift_id,))
        await self.db.execute(
            "UPDATE bookings SET status = 'shift_cancelled', cancelled_at = ? WHERE shift_id = ? AND status = 'booked'",
            (now.isoformat(), shift_id),
        )
        if self.documents is not None:
            await self.documents.safe(self.documents.on_shift_cancelled, shift_id)
        return [r["worker_id"] for r in rows]

    # --- запросы --------------------------------------------------------------
    async def list_for_worker(self, worker_id: int, *, active_only: bool = True, limit: int = 10) -> list[BookingView]:
        statuses = _IN_ACTIVE if active_only else "('booked','checked_in','checked_out','completed','no_show','late_cancel','cancelled','shift_cancelled')"
        order = "s.starts_at ASC" if active_only else "s.starts_at DESC"
        rows = await self.db.fetchall(
            f"""SELECT b.id AS b_id FROM bookings b JOIN shifts s ON s.id = b.shift_id
                WHERE b.worker_id = ? AND b.status IN {statuses} ORDER BY {order} LIMIT ?""",
            (worker_id, limit),
        )
        result = []
        for row in rows:
            booking = await self.require(row["b_id"])
            result.append(BookingView(booking, await self.shifts.require(booking.shift_id)))
        return result

    async def claim_due_reminders(self) -> list[BookingView]:
        """Записи, которым пора напомнить о смене. Флаг reminded ставится атомарно,
        поэтому напоминание уходит ровно один раз даже при параллельных запусках."""
        now = self.clock.now()
        soon = now + timedelta(minutes=self.settings.reminder_before_min)
        rows = await self.db.fetchall(
            """SELECT b.id FROM bookings b JOIN shifts s ON s.id = b.shift_id
               WHERE b.status = 'booked' AND b.reminded = 0 AND s.status = 'open'
                 AND s.starts_at > ? AND s.starts_at <= ?""",
            (now.isoformat(), soon.isoformat()),
        )
        views = []
        for row in rows:
            claimed = await self.db.execute_rowcount(
                "UPDATE bookings SET reminded = 1 WHERE id = ? AND reminded = 0", (row["id"],)
            )
            if claimed == 1:
                booking = await self.require(row["id"])
                views.append(BookingView(booking, await self.shifts.require(booking.shift_id)))
        return views

    async def roster(self, shift_id: int) -> list[Roster]:
        rows = await self.db.fetchall(
            f"SELECT * FROM bookings WHERE shift_id = ? AND status IN {_IN_COUNTED} ORDER BY id", (shift_id,)
        )
        roster = []
        for row in rows:
            booking = Booking.from_row(row)
            worker = await self.users.get(booking.worker_id)
            if worker is not None:
                roster.append(Roster(booking, worker))
        return roster
