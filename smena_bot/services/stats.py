"""Сводная статистика для администратора."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

from ..clock import Clock
from ..db import Database


@dataclass(frozen=True)
class Stats:
    workers: int
    employers: int
    employers_pending: int
    blocked: int
    open_shifts: int
    bookings_30d: dict[str, int] = field(default_factory=dict)
    payouts_pending: int = 0
    payouts_paid_30d: int = 0
    workers_by_region: dict[str, int] = field(default_factory=dict)

    @property
    def fill_rate(self) -> float | None:
        """Доля выполненных смен среди завершившихся записей за 30 дней."""
        done = self.bookings_30d.get("completed", 0)
        failed = self.bookings_30d.get("no_show", 0) + self.bookings_30d.get("late_cancel", 0)
        total = done + failed
        return round(100 * done / total, 1) if total else None


class StatsService:
    def __init__(self, db: Database, clock: Clock) -> None:
        self.db = db
        self.clock = clock

    async def _scalar(self, sql: str, params: tuple = ()) -> int:
        row = await self.db.fetchone(sql, params)
        return row[0] or 0

    async def overview(self) -> Stats:
        now = self.clock.now()
        since = (now - timedelta(days=30)).isoformat()
        alive = "deleted = 0"
        bookings = await self.db.fetchall(
            "SELECT status, COUNT(*) AS n FROM bookings WHERE created_at >= ? GROUP BY status", (since,)
        )
        regions = await self.db.fetchall(
            f"SELECT region, COUNT(*) AS n FROM users WHERE role = 'worker' AND {alive} GROUP BY region ORDER BY n DESC"
        )
        return Stats(
            workers=await self._scalar(f"SELECT COUNT(*) FROM users WHERE role = 'worker' AND {alive}"),
            employers=await self._scalar(f"SELECT COUNT(*) FROM users WHERE role = 'employer' AND verified = 1 AND {alive}"),
            employers_pending=await self._scalar(
                f"SELECT COUNT(*) FROM users WHERE role = 'employer' AND verified = 0 AND blocked = 0 AND {alive}"),
            blocked=await self._scalar(f"SELECT COUNT(*) FROM users WHERE blocked = 1 AND {alive}"),
            open_shifts=await self._scalar(
                "SELECT COUNT(*) FROM shifts WHERE status = 'open' AND starts_at > ?", (now.isoformat(),)),
            bookings_30d={r["status"]: r["n"] for r in bookings},
            payouts_pending=await self._scalar("SELECT SUM(amount) FROM payouts WHERE status = 'pending'"),
            payouts_paid_30d=await self._scalar(
                "SELECT SUM(amount) FROM payouts WHERE status = 'paid' AND paid_at >= ?", (since,)),
            workers_by_region={r["region"]: r["n"] for r in regions},
        )
