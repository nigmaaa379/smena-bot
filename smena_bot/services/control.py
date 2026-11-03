"""Центр контроля: автоматические проверки рисков платформы и ключевые метрики.

Каждая проверка — SQL по текущим данным. Результат — «находки» (control_findings) с понятным текстом,
что не так, почему это важно и что сделать. Находки живут своей жизнью:

* новая → «открыта» и попадает в дайджест администраторам (critical и warning);
* условие пропало → закрывается автоматически;
* администратор закрыл вручную («решено»), а условие осталось → откроется снова при следующей проверке;
* «игнорировать» — скрыть, пока условие держится; если серьёзность выросла — находка откроется снова.

Пороги — в Limits. Юридические (часы на пару, зависимость от одного заказчика) — ориентиры
для ручной проверки, а не позиция юриста: сверьте их с юристом и поправьте под свою модель.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Awaitable, Callable

from ..clock import Clock
from ..db import Database
from .control_checks import ControlChecks
from .control_rules import (CATEGORIES, RETENTION_DAYS, RULES, RULES_BY_CODE, SEVERITIES, SEVERITY_RANK, STATUSES,
                            Finding, Limits, Rule, RunReport, digest_text, find_contacts)
from .errors import ConflictError, DomainError, NotFoundError

__all__ = ["CATEGORIES", "RULES", "SEVERITIES", "STATUSES", "ControlService", "Finding", "Limits", "Rule", "RunReport",
           "digest_text", "find_contacts"]

log = logging.getLogger(__name__)

class ControlService(ControlChecks):
    def __init__(self, db: Database, clock: Clock, limits: Limits | None = None, vat_pct: int = 22) -> None:
        self.db = db
        self.clock = clock
        self.limits = limits or Limits()
        self.vat_pct = vat_pct
        self.checks: dict[str, Callable[[datetime], Awaitable[list[Finding]]]] = {
            r.code: getattr(self, f"_check_{r.code}") for r in RULES}

    # --- запуск -----------------------------------------------------------------------------------

    async def run(self) -> RunReport:
        started = self.clock.now()
        found: dict[str, list[Finding]] = {}
        failed: list[str] = []
        for code, check in self.checks.items():
            try:
                found[code] = await check(started)
            except Exception:
                # Упавшая проверка не закрывает свои находки: «не знаем» ≠ «всё хорошо».
                log.exception("control check %s failed", code)
                failed.append(code)
        new, resolved = await self._store(started, found)
        await self.db.execute("DELETE FROM control_findings WHERE status = 'resolved' AND resolved_at < ?",
                              ((started - timedelta(days=RETENTION_DAYS)).isoformat(),))
        finished = self.clock.now()
        total = await self._count_open()
        await self.db.execute(
            "INSERT INTO control_runs (started_at, finished_at, total, new, resolved, failed) VALUES (?, ?, ?, ?, ?, ?)",
            (started.isoformat(), finished.isoformat(), total, new, resolved, ",".join(failed)))
        await self.db.execute(
            "DELETE FROM control_runs WHERE id NOT IN (SELECT id FROM control_runs ORDER BY id DESC LIMIT 500)")
        if new or failed:
            log.info("control run: %s open, %s new, %s resolved, failed=%s", total, new, resolved, failed)
        return RunReport(started, finished, total, new, resolved, tuple(failed))

    async def _store(self, now: datetime, found: dict[str, list[Finding]]) -> tuple[int, int]:
        ts = now.isoformat()
        new = resolved = 0
        for code, findings in found.items():
            rule = RULES_BY_CODE[code]
            existing = {r["subject"]: r for r in await self.db.fetchall(
                "SELECT id, subject, status, severity FROM control_findings WHERE code = ?", (code,))}
            seen: set[str] = set()
            for f in findings:
                if f.subject in seen:
                    continue
                seen.add(f.subject)
                severity = f.severity or rule.severity
                values = (severity, f.title, f.detail, f.action, ",".join(str(u) for u in f.user_ids),
                          f.shift_id, f.booking_id, ts)
                row = existing.get(f.subject)
                if row is None:
                    await self.db.execute(
                        """INSERT INTO control_findings (code, subject, category, severity, title, detail, action,
                               user_ids, shift_id, booking_id, status, first_seen_at, last_seen_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)""",
                        (code, f.subject, rule.category, *values, ts))
                    new += 1
                    continue
                reopen = row["status"] == "resolved" or (
                    row["status"] == "ignored" and SEVERITY_RANK[severity] > SEVERITY_RANK[row["severity"]])
                if reopen:
                    new += 1
                await self.db.execute(
                    f"""UPDATE control_findings SET severity = ?, title = ?, detail = ?, action = ?, user_ids = ?,
                            shift_id = ?, booking_id = ?, last_seen_at = ?
                            {", status = 'open', notified = 0, resolved_at = NULL, resolved_by = NULL" if reopen else ""}
                        WHERE id = ?""", (*values, row["id"]))
            for subject, row in existing.items():
                if subject not in seen and row["status"] in ("open", "ignored"):
                    await self.db.execute(
                        "UPDATE control_findings SET status = 'resolved', resolved_at = ?, resolved_by = NULL, "
                        "note = CASE WHEN status = 'ignored' THEN note ELSE 'Условие больше не выполняется' END "
                        "WHERE id = ?", (ts, row["id"]))
                    resolved += 1
        return new, resolved

    async def _count_open(self) -> int:
        row = await self.db.fetchone("SELECT COUNT(*) AS n FROM control_findings WHERE status = 'open'")
        return row["n"]

    async def last_run(self) -> dict | None:
        row = await self.db.fetchone("SELECT * FROM control_runs ORDER BY id DESC LIMIT 1")
        if row is None:
            return None
        return {"started_at": row["started_at"], "finished_at": row["finished_at"], "total": row["total"],
                "new": row["new"], "resolved": row["resolved"],
                "failed": [x for x in (row["failed"] or "").split(",") if x]}

    # --- чтение и действия администратора ---------------------------------------------------------

    async def summary(self) -> dict:
        rows = await self.db.fetchall(
            "SELECT category, severity, COUNT(*) AS n FROM control_findings WHERE status = 'open' "
            "GROUP BY category, severity")
        by_severity = {s: 0 for s in SEVERITIES}
        by_category = {c: {s: 0 for s in SEVERITIES} for c in CATEGORIES}
        for r in rows:
            by_severity[r["severity"]] += r["n"]
            by_category.setdefault(r["category"], {s: 0 for s in SEVERITIES})[r["severity"]] += r["n"]
        ignored = await self.db.fetchone("SELECT COUNT(*) AS n FROM control_findings WHERE status = 'ignored'")
        return {"open": sum(by_severity.values()), "by_severity": by_severity, "by_category": by_category,
                "ignored": ignored["n"]}

    async def list_findings(self, *, status: str = "open", severity: str | None = None,
                            category: str | None = None, code: str | None = None,
                            limit: int = 100, offset: int = 0) -> tuple[list[dict], int]:
        where, params = [], []
        if status != "all":
            where.append("status = ?")
            params.append(status)
        if severity:
            where.append("severity = ?")
            params.append(severity)
        if category:
            where.append("category = ?")
            params.append(category)
        if code:
            where.append("code = ?")
            params.append(code)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        total = (await self.db.fetchone(f"SELECT COUNT(*) AS n FROM control_findings {clause}", params))["n"]
        rows = await self.db.fetchall(
            f"""SELECT * FROM control_findings {clause}
                ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END,
                         first_seen_at DESC, id DESC LIMIT ? OFFSET ?""", (*params, limit, offset))
        ids = {int(u) for r in rows for u in (r["user_ids"] or "").split(",") if u}
        users = await self._users(ids)
        return [self._finding_json(r, users) for r in rows], total

    async def get(self, finding_id: int) -> dict:
        row = await self.db.fetchone("SELECT * FROM control_findings WHERE id = ?", (finding_id,))
        if row is None:
            raise NotFoundError("Находка не найдена.")
        ids = {int(u) for u in (row["user_ids"] or "").split(",") if u}
        return self._finding_json(row, await self._users(ids))

    async def set_status(self, admin_id: int, finding_id: int, status: str, note: str = "") -> dict:
        if status not in STATUSES:
            raise DomainError("Статус: open, resolved или ignored.")
        row = await self.db.fetchone("SELECT status FROM control_findings WHERE id = ?", (finding_id,))
        if row is None:
            raise NotFoundError("Находка не найдена.")
        if row["status"] == status:
            raise ConflictError("Находка уже в этом статусе.")
        now = self.clock.now().isoformat()
        if status == "open":
            await self.db.execute(
                "UPDATE control_findings SET status = 'open', resolved_at = NULL, resolved_by = NULL, note = ? "
                "WHERE id = ?", (note[:500], finding_id))
        else:
            await self.db.execute(
                "UPDATE control_findings SET status = ?, resolved_at = ?, resolved_by = ?, note = ?, notified = 1 "
                "WHERE id = ?", (status, now, admin_id, note[:500], finding_id))
        log.info("control finding %s → %s by %s", finding_id, status, admin_id)
        return await self.get(finding_id)

    async def unnotified(self, limit: int = 50) -> list[dict]:
        rows = await self.db.fetchall(
            """SELECT * FROM control_findings WHERE status = 'open' AND notified = 0 AND severity != 'info'
               ORDER BY CASE severity WHEN 'critical' THEN 0 ELSE 1 END, id LIMIT ?""", (limit,))
        return [self._finding_json(r, {}) for r in rows]

    async def mark_notified(self, ids: list[int]) -> None:
        for finding_id in ids:
            await self.db.execute("UPDATE control_findings SET notified = 1 WHERE id = ?", (finding_id,))

    async def mark_all_notified(self) -> None:
        await self.db.execute("UPDATE control_findings SET notified = 1 WHERE status = 'open' AND notified = 0")

    async def _users(self, ids: set[int]) -> dict[int, dict]:
        users: dict[int, dict] = {}
        for user_id in ids:
            row = await self.db.fetchone(
                "SELECT id, role, full_name, company_name, phone, blocked, deleted FROM users WHERE id = ?", (user_id,))
            if row is not None:
                users[user_id] = {"id": row["id"], "role": row["role"],
                                  "name": row["company_name"] or row["full_name"], "phone": row["phone"],
                                  "blocked": bool(row["blocked"]), "deleted": bool(row["deleted"])}
        return users

    @staticmethod
    def _finding_json(row, users: dict[int, dict]) -> dict:
        rule = RULES_BY_CODE.get(row["code"])
        user_ids = [int(u) for u in (row["user_ids"] or "").split(",") if u]
        return {
            "id": row["id"], "code": row["code"], "category": row["category"],
            "category_title": CATEGORIES.get(row["category"], row["category"]),
            "severity": row["severity"], "title": row["title"], "detail": row["detail"], "action": row["action"],
            "why": rule.why if rule else "", "rule_title": rule.title if rule else row["code"],
            "status": row["status"], "users": [users.get(u, {"id": u}) for u in user_ids],
            "shift_id": row["shift_id"], "booking_id": row["booking_id"],
            "first_seen_at": row["first_seen_at"], "last_seen_at": row["last_seen_at"],
            "resolved_at": row["resolved_at"], "resolved_by": row["resolved_by"], "note": row["note"] or "",
        }

    @staticmethod
    def rules() -> list[dict]:
        return [{"code": r.code, "category": r.category, "category_title": CATEGORIES[r.category],
                 "severity": r.severity, "title": r.title, "why": r.why} for r in RULES]

    def limits_json(self) -> dict:
        return dict(self.limits.__dict__)

    # --- метрики ------------------------------------------------------------------------------------

    async def kpis(self, days: int = 30) -> list[dict]:
        now = self.clock.now()
        since, prev = (now - timedelta(days=days)).isoformat(), (now - timedelta(days=2 * days)).isoformat()
        ts = now.isoformat()
        rows = await self.db.fetchall(
            """SELECT b.status, COUNT(*) AS n FROM bookings b JOIN shifts s ON s.id = b.shift_id
               WHERE s.starts_at >= ? AND s.starts_at < ? GROUP BY b.status""", (since, ts))
        by = {r["status"]: r["n"] for r in rows}
        done, no_show, late = by.get("completed", 0), by.get("no_show", 0), by.get("late_cancel", 0)
        ended = done + no_show + late

        async def scalar(sql: str, params: tuple = ()) -> float:
            row = await self.db.fetchone(sql, params)
            return (row[0] or 0) if row else 0

        gmv = await scalar("SELECT SUM(amount) FROM payouts WHERE created_at >= ?", (since,))
        # после расчёта смены в fee_charged — фактическая выручка (тариф мог снизиться до «Своей команды»)
        fee = await scalar("SELECT SUM(COALESCE(fee_charged, fee)) FROM escrow_deposits "
                           "WHERE status IN ('succeeded', 'settled') AND paid_at >= ?", (since,))
        subscriptions = -await scalar(
            "SELECT SUM(amount) FROM balance_entries WHERE kind = 'subscription' AND created_at >= ?", (since,))
        hires = await scalar(
            "SELECT SUM(fee) FROM staff_transfers WHERE status = 'accepted' AND decided_at >= ?", (since,))
        instant = await scalar("SELECT SUM(instant_fee) FROM payouts WHERE created_at >= ?", (since,))
        revenue = fee + subscriptions + hires + instant
        active = """SELECT COUNT(DISTINCT {col}) FROM bookings b JOIN shifts s ON s.id = b.shift_id
                    WHERE b.status = 'completed' AND s.starts_at >= ? AND s.starts_at < ?"""
        employers = await scalar(active.format(col="s.employer_id"), (since, ts))
        workers = await scalar(active.format(col="b.worker_id"), (since, ts))
        repeat = await scalar(
            """SELECT COUNT(*) FROM bookings b JOIN shifts s ON s.id = b.shift_id
               WHERE b.status = 'completed' AND s.starts_at >= ? AND s.starts_at < ? AND EXISTS (
                   SELECT 1 FROM bookings b2 JOIN shifts s2 ON s2.id = b2.shift_id
                   WHERE b2.worker_id = b.worker_id AND s2.employer_id = s.employer_id
                     AND b2.status = 'completed' AND s2.starts_at < s.starts_at)""", (since, ts))
        prev_employers = await self.db.fetchall(
            """SELECT DISTINCT s.employer_id FROM bookings b JOIN shifts s ON s.id = b.shift_id
               WHERE b.status = 'completed' AND s.starts_at >= ? AND s.starts_at < ?""", (prev, since))
        cur = {r[0] for r in await self.db.fetchall(
            """SELECT DISTINCT s.employer_id FROM bookings b JOIN shifts s ON s.id = b.shift_id
               WHERE b.status = 'completed' AND s.starts_at >= ? AND s.starts_at < ?""", (since, ts))}
        churned = sum(1 for r in prev_employers if r[0] not in cur)
        pairs = await scalar(
            f"""SELECT COUNT(*) FROM (SELECT b.worker_id, s.employer_id FROM bookings b
                JOIN shifts s ON s.id = b.shift_id WHERE b.status = 'completed' AND s.starts_at >= ?
                GROUP BY b.worker_id, s.employer_id HAVING COUNT(*) >= {int(self.limits.leak_min_shifts)})""",
            ((now - timedelta(days=self.limits.leak_lookback_days)).isoformat(),))
        gone = await scalar("SELECT COUNT(*) FROM control_findings WHERE code = 'pair_gone' AND status != 'resolved'")
        open_critical = await scalar(
            "SELECT COUNT(*) FROM control_findings WHERE status = 'open' AND severity = 'critical'")

        def pct(a: float, b: float) -> float | None:
            return round(100 * a / b, 1) if b else None

        def kpi(key, title, value, unit="", target=None, good=None, hint=""):
            ok = None
            if value is not None and target is not None:
                ok = value >= target if good == "high" else value <= target
            return {"key": key, "title": title, "value": value, "unit": unit, "target": target,
                    "good": good, "ok": ok, "hint": hint}

        return [
            kpi("fill_rate", "Выходимость", pct(done, ended), "%", 90, "high",
                "Доля выполненных смен среди завершившихся записей."),
            kpi("no_show_rate", "Невыходы", pct(no_show, ended), "%", 5, "low", "Не пришли без отмены."),
            kpi("completed", "Выполнено смен", done, "", None, None, f"За {days} дней."),
            kpi("gmv", "Оборот (выплаты исполнителям)", gmv, "₽", None, None, f"Начислено за {days} дней."),
            kpi("commission", "Комиссия сервиса", fee, "₽", None, None, "По оплаченным депозитам."),
            kpi("take_rate", "Доля комиссии", pct(fee, gmv), "%", None, None, "Комиссия / оборот."),
            kpi("subscriptions", "Подписки", subscriptions, "₽", None, None, "Списано за тарифы «Бизнес» и «Сеть»."),
            kpi("hire_fees", "Переводы в штат", hires, "₽", None, None, "Плата за принятые предложения."),
            kpi("instant_fees", "Мгновенные выплаты", instant, "₽", None, None, "Комиссия 1% с ускоренных выплат."),
            kpi("revenue", "Выручка сервиса", revenue, "₽", None, None,
                "Комиссия + подписки + переводы в штат + мгновенные выплаты."),
            kpi("active_employers", "Активных компаний", employers, "", None, None, "С выполненной сменой."),
            kpi("active_workers", "Активных исполнителей", workers, "", None, None, "С выполненной сменой."),
            kpi("repeat_share", "Повторные пары", pct(repeat, done), "%", None, None,
                "Смены, где исполнитель уже работал у этого заказчика: удержание — хорошо, но следите за "
                "признаками трудовых отношений."),
            kpi("leak_rate", "Подозрение на уход мимо", pct(gone, pairs), "%", 15, "low",
                "Сработавшиеся пары, пропавшие с платформы, от всех устойчивых пар."),
            kpi("employer_churn", "Отток компаний", pct(churned, len(prev_employers)), "%", 20, "low",
                "Были активны в прошлом периоде, в текущем — ни одной смены."),
            kpi("critical_open", "Критичных проблем", open_critical, "", 0, "low", "Открытые находки «критично»."),
        ]
