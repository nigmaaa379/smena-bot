"""Выплаты исполнителям: начисления после подтверждения смены и отметка «выплачено».

Денежные переводы бот не проводит: администратор переводит деньги по СБП
(номер телефона исполнителя + банк) и отмечает выплату. Номера карт не храним.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass

from ..clock import Clock
from ..config import Settings
from ..db import Database
from ..models import Payout, Shift, User
from .errors import ConflictError, NotFoundError, PermissionDeniedError
from .shifts import ShiftService

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

CSV_HEADER = ("ID выплаты", "Начислено", "Дата смены", "Смена", "Исполнитель", "ИНН",
              "Телефон (СБП)", "Банк", "Сумма, ₽")


def csv_safe(value: object) -> str:
    """Защита от формульных инъекций при открытии выгрузки в Excel (OWASP CSV Injection)."""
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(_FORMULA_PREFIXES) else text


@dataclass(frozen=True)
class PayoutView:
    payout: Payout
    shift: Shift
    worker: User


@dataclass(frozen=True)
class Earnings:
    pending: int
    paid: int
    month: int
    completed: int
    recent: list[PayoutView]


class PayoutService:
    def __init__(self, db: Database, clock: Clock, settings: Settings, shifts: ShiftService) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings
        self.shifts = shifts

    # --- чтение ------------------------------------------------------------------------
    async def _views(self, where: str, params: tuple, limit: int | None = None) -> list[PayoutView]:
        # where — только константы из этого модуля, значения передаются параметрами.
        sql = (f"SELECT p.*, b.shift_id FROM payouts p JOIN bookings b ON b.id = p.booking_id "
               f"WHERE {where} ORDER BY p.created_at DESC, p.id DESC")
        if limit is not None:
            sql += " LIMIT ?"
            params = (*params, limit)
        views = []
        for row in await self.db.fetchall(sql, params):
            shift = await self.shifts.require(row["shift_id"])
            # Без фильтра deleted: история выплат сохраняется и для обезличенных аккаунтов.
            worker = User.from_row(await self.db.fetchone("SELECT * FROM users WHERE id = ?", (row["worker_id"],)))
            views.append(PayoutView(Payout.from_row(row), shift, worker))
        return views

    async def get(self, payout_id: int) -> PayoutView | None:
        views = await self._views("p.id = ?", (payout_id,))
        return views[0] if views else None

    async def earnings(self, worker_id: int, recent: int = 5) -> Earnings:
        now = self.clock.now()
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        row = await self.db.fetchone(
            """SELECT COALESCE(SUM(CASE WHEN status = 'pending' THEN amount - instant_fee END), 0) AS pending,
                      COALESCE(SUM(CASE WHEN status = 'paid' THEN amount - instant_fee END), 0) AS paid,
                      COALESCE(SUM(CASE WHEN created_at >= ? THEN amount - instant_fee END), 0) AS month,
                      COUNT(*) AS completed
               FROM payouts WHERE worker_id = ?""",
            (month_start.isoformat(), worker_id),
        )
        views = await self._views("p.worker_id = ?", (worker_id,), limit=recent)
        return Earnings(pending=row["pending"], paid=row["paid"], month=row["month"],
                        completed=row["completed"], recent=views)

    async def pending_summary(self) -> tuple[int, int]:
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total FROM payouts WHERE status = 'pending'"
        )
        return row["n"], row["total"]

    async def list_pending(self, limit: int = 20) -> list[PayoutView]:
        return await self._views("p.status = 'pending'", (), limit=limit)

    # --- администрирование ---------------------------------------------------------------
    def _require_admin(self, admin_id: int) -> None:
        if admin_id not in self.settings.admin_ids:
            raise PermissionDeniedError("Недостаточно прав.")

    async def mark_paid(self, admin_id: int, payout_id: int) -> PayoutView:
        self._require_admin(admin_id)
        current = await self.db.fetchone("SELECT provider_payout_id FROM payouts WHERE id = ?", (payout_id,))
        if current is not None and current["provider_payout_id"]:
            raise ConflictError("Выплата уже отправлена через платёжный сервис — дождитесь результата.")
        changed = await self.db.execute_rowcount(
            "UPDATE payouts SET status = 'paid', paid_at = ?, paid_by = ? WHERE id = ? AND status = 'pending'",
            (self.clock.now().isoformat(), admin_id, payout_id),
        )
        view = await self.get(payout_id)
        if view is None:
            raise NotFoundError("Выплата не найдена.")
        if changed != 1:
            raise ConflictError("Выплата уже отмечена как переведённая.")
        return view

    async def export_pending_csv(self, admin_id: int) -> tuple[bytes, int]:
        """CSV для бухгалтерии/реестра переводов. ';' и BOM — чтобы Excel открыл кириллицу."""
        self._require_admin(admin_id)
        views = await self._views("p.status = 'pending'", ())
        buf = io.StringIO()
        writer = csv.writer(buf, delimiter=";")
        writer.writerow(CSV_HEADER)
        from .wallet import payout_destination

        for v in reversed(views):  # от старых к новым
            dest = await payout_destination(self.db, v.worker.id)
            # Для ручного перевода — СБП из кошелька; карта (токен ЮKassa) вручную недоступна.
            phone = dest.phone if dest and not dest.token else v.worker.phone
            bank = (dest.bank if not dest.token else f"{dest.title} (только через ЮKassa)") if dest else ""
            writer.writerow([csv_safe(x) for x in (
                v.payout.id, f"{v.payout.created_at:%d.%m.%Y}", f"{v.shift.starts_at:%d.%m.%Y}", v.shift.title,
                v.worker.full_name, v.worker.inn, phone, bank, v.payout.net,
            )])
        return buf.getvalue().encode("utf-8-sig"), len(views)
