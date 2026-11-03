"""Отметки на смене: приход, уход, подтверждение работодателем, невыходы."""
from __future__ import annotations

import hmac
from dataclasses import dataclass
from datetime import timedelta

from ..clock import Clock
from ..config import Settings
from ..db import Database
from ..geo import distance_m
from ..models import Booking, Shift, User
from .bookings import BookingService, attendance_anchor
from .errors import ConflictError, DomainError, NotFoundError, PermissionDeniedError
from .shifts import ShiftService
from .users import UserService


MAX_CODE_ATTEMPTS = 5  # после 5 неверных кодов — только геопозиция: 4 цифры не перебрать


@dataclass(frozen=True)
class AttendanceResult:
    booking: Booking
    shift: Shift
    worker: User


class AttendanceService:
    documents = None  # DocumentService — назначается в Services.build
    team = None       # TeamService — начисление (обычная/мгновенная выплата) и автодобавление в команду

    def __init__(self, db: Database, clock: Clock, settings: Settings, users: UserService,
                 shifts: ShiftService, bookings: BookingService) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings
        self.users = users
        self.shifts = shifts
        self.bookings = bookings

    async def _transition(self, booking_id: int, from_statuses: tuple[str, ...], to_status: str,
                          stamp_column: str | None = None) -> None:
        """Атомарная смена статуса: срабатывает только из ожидаемого состояния."""
        placeholders = ", ".join("?" for _ in from_statuses)
        stamp = f", {stamp_column} = ?" if stamp_column else ""
        params = [to_status] + ([self.clock.now().isoformat()] if stamp_column else []) + [booking_id, *from_statuses]
        changed = await self.db.execute_rowcount(
            f"UPDATE bookings SET status = ?{stamp} WHERE id = ? AND status IN ({placeholders})", params
        )
        if changed != 1:
            raise ConflictError("Статус записи уже изменился. Обновите список.")

    async def _worker_booking(self, worker_id: int, booking_id: int) -> tuple[Booking, Shift]:
        booking = await self.bookings.require_own(worker_id, booking_id)
        return booking, await self.shifts.require(booking.shift_id)

    def _check_window(self, shift: Shift, booking: Booking) -> None:
        now = self.clock.now()
        opens = shift.starts_at - timedelta(minutes=self.settings.checkin_before_min)
        closes = attendance_anchor(shift, booking) + timedelta(minutes=self.settings.checkin_after_min)
        if now < opens:
            raise DomainError(f"Отметиться можно с {opens:%H:%M} ({self.settings.checkin_before_min} мин до начала).")
        if now > closes:
            raise DomainError("Время для отметки прихода истекло. Свяжитесь с работодателем.")

    async def _check_in(self, worker_id: int, booking_id: int) -> tuple[Booking, Shift]:
        booking, shift = await self._worker_booking(worker_id, booking_id)
        if booking.status == "checked_in":
            raise ConflictError("Вы уже отметились на этой смене.")
        if booking.status != "booked":
            raise ConflictError("По этой записи отметка недоступна.")
        if shift.status != "open":
            raise ConflictError("Смена отменена работодателем.")
        self._check_window(shift, booking)
        return booking, shift

    async def check_in_by_location(self, worker_id: int, booking_id: int, lat: float, lon: float) -> AttendanceResult:
        booking, shift = await self._check_in(worker_id, booking_id)
        distance = distance_m(lat, lon, shift.lat, shift.lon)
        if distance > self.settings.checkin_radius_m:
            raise DomainError(
                f"Вы в {distance:.0f} м от объекта, нужно не дальше {self.settings.checkin_radius_m} м. "
                "Подойдите ближе или введите код у работодателя."
            )
        await self._transition(booking.id, ("booked",), "checked_in", "checkin_at")
        return await self._result(booking.id)

    async def check_in_by_code(self, worker_id: int, booking_id: int, code: str) -> AttendanceResult:
        booking, shift = await self._check_in(worker_id, booking_id)
        attempts = await self.db.fetchone("SELECT code_attempts FROM bookings WHERE id = ?", (booking.id,))
        if attempts["code_attempts"] >= MAX_CODE_ATTEMPTS:
            raise PermissionDeniedError(
                "Слишком много неверных кодов. Отметьтесь по геопозиции на объекте или свяжитесь с работодателем."
            )
        # compare_digest — сравнение без утечки по времени
        if not shift.checkin_code or not hmac.compare_digest(code.strip(), shift.checkin_code):
            await self.db.execute("UPDATE bookings SET code_attempts = code_attempts + 1 WHERE id = ?", (booking.id,))
            raise DomainError("Неверный код. Уточните его у работодателя на объекте.")
        await self._transition(booking.id, ("booked",), "checked_in", "checkin_at")
        return await self._result(booking.id)

    async def check_out(self, worker_id: int, booking_id: int) -> AttendanceResult:
        booking, _ = await self._worker_booking(worker_id, booking_id)
        if booking.status != "checked_in":
            raise ConflictError("Сначала отметьте приход на смену.")
        await self._transition(booking.id, ("checked_in",), "checked_out", "checkout_at")
        return await self._result(booking.id)

    # --- работодатель -----------------------------------------------------------------
    async def _employer_booking(self, employer_id: int, booking_id: int) -> tuple[Booking, Shift]:
        booking = await self.bookings.require(booking_id)
        shift = await self.shifts.require(booking.shift_id)
        if shift.employer_id != employer_id:
            raise NotFoundError("Запись не найдена.")
        return booking, shift

    async def confirm(self, employer_id: int, booking_id: int) -> AttendanceResult:
        """Работодатель подтверждает выполненную смену → создаётся выплата."""
        booking, shift = await self._employer_booking(employer_id, booking_id)
        if booking.status not in ("checked_in", "checked_out"):
            raise ConflictError("Подтвердить можно только смену, на которую исполнитель отметился.")
        if await self.db.fetchone("SELECT 1 FROM disputes WHERE booking_id = ? AND status = 'open'", (booking.id,)):
            raise ConflictError("По смене открыт спор — решение примет поддержка НаСмену.")
        await self._complete(booking, shift)
        return await self._result(booking.id)

    async def _complete(self, booking: Booking, shift: Shift, accepted_by: str = "confirm") -> None:
        await self._transition(booking.id, ("checked_in", "checked_out"), "completed")
        if self.team is not None:
            await self.team.accrue(booking.id, booking.worker_id, shift.pay)
            await self.team.on_completed(booking.id)
        else:
            await self.db.execute(
                "INSERT OR IGNORE INTO payouts (booking_id, worker_id, amount, created_at) VALUES (?, ?, ?, ?)",
                (booking.id, booking.worker_id, shift.pay, self.clock.now().isoformat()),
            )
        if self.documents is not None:
            # Подтверждение заказчиком — его подпись акта; молчание — приёмка по оферте.
            await self.documents.safe(self.documents.on_completed, booking.id, accepted_by)

    async def auto_confirm(self) -> list[AttendanceResult]:
        """Фоновая задача: работодатель не подтвердил смену за N часов после окончания —
        подтверждаем сами, чтобы исполнитель, отметившийся на месте, получил оплату."""
        deadline = self.clock.now() - timedelta(hours=self.settings.auto_confirm_after_h)
        rows = await self.db.fetchall(
            """SELECT b.id FROM bookings b JOIN shifts s ON s.id = b.shift_id
               WHERE b.status IN ('checked_in', 'checked_out') AND s.ends_at <= ?
                 AND NOT EXISTS (SELECT 1 FROM disputes x WHERE x.booking_id = b.id AND x.status = 'open')""",
            (deadline.isoformat(),),
        )
        results = []
        for row in rows:
            booking = await self.bookings.require(row["id"])
            shift = await self.shifts.require(booking.shift_id)
            try:
                await self._complete(booking, shift, accepted_by="auto")
            except DomainError:  # работодатель успел подтвердить параллельно
                continue
            results.append(await self._result(booking.id))
        return results

    async def mark_no_show(self, employer_id: int, booking_id: int) -> AttendanceResult:
        booking, shift = await self._employer_booking(employer_id, booking_id)
        if booking.status != "booked":
            raise ConflictError("Исполнитель уже отметился или запись неактивна.")
        if self.clock.now() <= attendance_anchor(shift, booking) + timedelta(minutes=self.settings.checkin_after_min):
            raise DomainError("Отметить невыход можно после закрытия окна отметки прихода.")
        await self._transition(booking.id, ("booked",), "no_show")
        await self.users.add_strike(booking.worker_id)
        return await self._result(booking.id)

    async def auto_no_shows(self) -> list[AttendanceResult]:
        """Фоновая задача: записи без отметки прихода после окна → невыход + штраф."""
        deadline = self.clock.now() - timedelta(minutes=self.settings.no_show_after_min)
        rows = await self.db.fetchall(
            """SELECT b.id FROM bookings b JOIN shifts s ON s.id = b.shift_id
               WHERE b.status = 'booked' AND s.status = 'open' AND MAX(s.starts_at, b.created_at) <= ?""",
            (deadline.isoformat(),),
        )
        results = []
        for row in rows:
            try:
                await self._transition(row["id"], ("booked",), "no_show")
            except DomainError:
                continue
            result = await self._result(row["id"])
            await self.users.add_strike(result.worker.id)
            results.append(await self._result(row["id"]))
        return results

    async def _result(self, booking_id: int) -> AttendanceResult:
        booking = await self.bookings.require(booking_id)
        shift = await self.shifts.require(booking.shift_id)
        worker = await self.users.get(booking.worker_id)
        return AttendanceResult(booking, shift, worker)
