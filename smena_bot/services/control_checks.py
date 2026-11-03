"""Центр контроля: проверки. Каждая — SQL по текущим данным, результат — список находок (Finding)."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta

from ..db import Database
from . import pricing
from .control_rules import FAILED, WORKING, Finding, Limits, _age, _in, _money, _months_back, find_contacts


class ControlChecks:
    """Методы `_check_<code>` для каждого правила из RULES. Нужны self.db и self.limits."""

    db: Database
    limits: Limits
    vat_pct: int

    # --- проверки: закон и налоги -------------------------------------------------------------------

    async def _pair_rows(self, since: str, until: str | None = None, statuses=WORKING):
        sql = f"""SELECT b.worker_id, s.employer_id, COUNT(*) AS n,
                         SUM((julianday(s.ends_at) - julianday(s.starts_at)) * 24) AS hours,
                         SUM(s.pay) AS pay, MAX(s.starts_at) AS last_at
                  FROM bookings b JOIN shifts s ON s.id = b.shift_id
                  WHERE b.status IN ({_in(statuses)}) AND s.starts_at >= ? {"AND s.starts_at < ?" if until else ""}
                  GROUP BY b.worker_id, s.employer_id"""
        return await self.db.fetchall(sql, (since, until) if until else (since,))

    async def _names(self, ids) -> dict[int, str]:
        names: dict[int, str] = {}
        for user_id in set(ids):
            row = await self.db.fetchone("SELECT full_name, company_name FROM users WHERE id = ?", (user_id,))
            names[user_id] = (row["company_name"] or row["full_name"]) if row else f"#{user_id}"
        return names

    async def _check_pair_hours(self, now: datetime) -> list[Finding]:
        lim = self.limits
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = (start + timedelta(days=32)).replace(day=1)
        rows = [r for r in await self._pair_rows(start.isoformat(), end.isoformat())
                if r["hours"] >= lim.pair_month_hours_warn]
        names = await self._names([r["worker_id"] for r in rows] + [r["employer_id"] for r in rows])
        month = f"{start:%m.%Y}"
        out = []
        for r in rows:
            hours = round(r["hours"], 1)
            over = hours >= lim.pair_month_hours
            out.append(Finding(
                "pair_hours", f"{r['worker_id']}:{r['employer_id']}:{start:%Y-%m}",
                f"{names[r['worker_id']]} — {hours} ч у «{names[r['employer_id']]}» за {month}",
                f"{r['n']} смен (с запланированными) на {hours} ч при ориентире {lim.pair_month_hours} ч в месяц.",
                "Не давайте новых смен этой паре до конца месяца; предложите исполнителю другие компании. "
                "Если это постоянная потребность заказчика — обсудите с ним штатный найм или аутстаффинг."
                if over else "Предупредите заказчика, что лимит близко; новые смены этой паре — через ручную проверку.",
                "critical" if over else "warning", (r["worker_id"], r["employer_id"])))
        return out

    async def _check_pair_streak(self, now: datetime) -> list[Finding]:
        lim = self.limits
        since = (now - timedelta(days=400)).replace(day=1).isoformat()
        rows = await self.db.fetchall(
            """SELECT DISTINCT b.worker_id, s.employer_id, substr(s.starts_at, 1, 7) AS month
               FROM bookings b JOIN shifts s ON s.id = b.shift_id
               WHERE b.status = 'completed' AND s.starts_at >= ?""", (since,))
        months: dict[tuple[int, int], set[str]] = defaultdict(set)
        for r in rows:
            months[(r["worker_id"], r["employer_id"])].add(r["month"])
        current = f"{now:%Y-%m}"
        out_rows = []
        for pair, have in months.items():
            # серия заканчивается текущим или прошлым месяцем (текущий может быть ещё не отработан)
            anchor = current if current in have else _months_back(current, 1)
            streak = 0
            while _months_back(anchor, streak) in have:
                streak += 1
            if streak >= lim.pair_streak_warn:
                out_rows.append((pair, streak))
        names = await self._names([p for (pair, _) in out_rows for p in pair])
        return [Finding(
            "pair_streak", f"{w}:{e}",
            f"{names[w]} — {streak} мес. подряд у «{names[e]}»",
            f"Выполненные смены у одного заказчика {streak} календарных месяцев подряд.",
            "Проверьте, не подменяет ли пара трудовые отношения: разнообразьте заказчиков исполнителя, "
            "не закрепляйте его за одной компанией.",
            "critical" if streak >= lim.pair_streak_critical else "warning", (w, e))
            for (w, e), streak in out_rows]

    async def _check_dependence(self, now: datetime) -> list[Finding]:
        lim = self.limits
        rows = await self._pair_rows((now - timedelta(days=90)).isoformat(), statuses=("completed",))
        total: dict[int, tuple[int, int]] = defaultdict(lambda: (0, 0))
        for r in rows:
            n, pay = total[r["worker_id"]]
            total[r["worker_id"]] = (n + r["n"], pay + (r["pay"] or 0))
        hits = []
        for r in rows:
            n, pay = total[r["worker_id"]]
            if n >= lim.dependence_min_shifts and pay and (r["pay"] or 0) / pay >= lim.dependence_share:
                hits.append((r, round(100 * r["pay"] / pay)))
        names = await self._names([r["worker_id"] for r, _ in hits] + [r["employer_id"] for r, _ in hits])
        return [Finding(
            "dependence", f"{r['worker_id']}:{r['employer_id']}",
            f"{names[r['worker_id']]}: {share}% дохода от «{names[r['employer_id']]}»",
            f"За 90 дней {total[r['worker_id']][0]} смен, из них {r['n']} у одного заказчика "
            f"({_money(r['pay'])} из {_money(total[r['worker_id']][1])}).",
            "Покажите исполнителю смены других компаний; при сохранении доли — разберите пару с юристом.",
            None, (r["worker_id"], r["employer_id"])) for r, share in hits]

    async def _check_regular_pair(self, now: datetime) -> list[Finding]:
        lim = self.limits
        rows = [r for r in await self._pair_rows((now - timedelta(days=30)).isoformat(), statuses=("completed",))
                if r["n"] >= lim.regular_pair_shifts]
        names = await self._names([r["worker_id"] for r in rows] + [r["employer_id"] for r in rows])
        return [Finding(
            "regular_pair", f"{r['worker_id']}:{r['employer_id']}",
            f"{names[r['worker_id']]} — {r['n']} смен за 30 дней у «{names[r['employer_id']]}»",
            f"Почти ежедневная работа у одного заказчика ({round(r['hours'])} ч).",
            "Предложите заказчику штатного сотрудника или аутстаффинг; ограничьте смены пары.",
            None, (r["worker_id"], r["employer_id"])) for r in rows]

    async def _check_tax_booked(self, now: datetime) -> list[Finding]:
        rows = await self.db.fetchall(
            """SELECT u.id, u.full_name, u.tax_status, COUNT(*) AS n, MIN(s.starts_at) AS first_at
               FROM bookings b JOIN shifts s ON s.id = b.shift_id JOIN users u ON u.id = b.worker_id
               WHERE b.status IN ('booked', 'checked_in', 'checked_out') AND u.tax_status != 'confirmed'
               GROUP BY u.id""")
        status = {"pending": "не проверен", "not_registered": "не самозанятый", "error": "ошибка проверки ФНС"}
        return [Finding(
            "tax_booked", str(r["id"]), f"{r['full_name']}: {status.get(r['tax_status'], r['tax_status'])}",
            f"Активных записей: {r['n']}, ближайшая смена {r['first_at'][:16].replace('T', ' ')}.",
            "Попросите исполнителя восстановить статус в «Мой налог» и перепроверьте; если не успевает — "
            "снимите с смены и предупредите заказчика.", None, (r["id"],)) for r in rows]

    async def _check_tax_stale(self, now: datetime) -> list[Finding]:
        lim = self.limits
        border = (now - timedelta(days=lim.tax_stale_days)).isoformat()
        rows = await self.db.fetchall(
            """SELECT u.id, u.full_name, u.tax_checked_at FROM users u
               WHERE u.role = 'worker' AND u.deleted = 0 AND u.blocked = 0 AND u.tax_status = 'confirmed'
                 AND (u.tax_checked_at IS NULL OR u.tax_checked_at < ?)
                 AND EXISTS (SELECT 1 FROM bookings b JOIN shifts s ON s.id = b.shift_id WHERE b.worker_id = u.id
                             AND (b.status IN ('booked', 'checked_in', 'checked_out')
                                  OR (b.status = 'completed' AND s.starts_at >= ?)))""",
            (border, (now - timedelta(days=30)).isoformat()))
        return [Finding(
            "tax_stale", str(r["id"]), f"{r['full_name']}: статус НПД проверяли "
            + (r["tax_checked_at"][:10] if r["tax_checked_at"] else "никогда"),
            f"Исполнитель работает, а последняя проверка старше {lim.tax_stale_days} дней.",
            "Проверьте, работает ли ежемесячная перепроверка статуса (задача tax_checked) и доступен ли сервис ФНС.",
            None, (r["id"],)) for r in rows]

    async def _check_minor(self, now: datetime) -> list[Finding]:
        today = now.date()
        rows = await self.db.fetchall(
            "SELECT id, full_name, birth_date FROM users WHERE role = 'worker' AND deleted = 0 AND birth_date IS NOT NULL")
        out = []
        for r in rows:
            try:
                born = date.fromisoformat(r["birth_date"][:10])
            except ValueError:
                continue
            if _age(born, today) < 18:
                out.append(Finding("minor", str(r["id"]), f"{r['full_name']}: {_age(born, today)} лет",
                                   f"Дата рождения {born:%d.%m.%Y}.",
                                   "Заблокируйте аккаунт до совершеннолетия и снимите со смен.", None, (r["id"],)))
        return out

    async def _check_contract_missing(self, now: datetime) -> list[Finding]:
        rows = await self.db.fetchall(
            f"""SELECT b.id, b.status, b.worker_id, s.id AS shift_id, s.employer_id, s.title, s.starts_at
                FROM bookings b JOIN shifts s ON s.id = b.shift_id
                WHERE b.status IN ({_in(WORKING)}) AND b.created_at < ? AND s.starts_at >= ?
                  AND NOT EXISTS (SELECT 1 FROM documents d WHERE d.kind = 'contract' AND d.booking_id = b.id
                                  AND d.status != 'cancelled')
                ORDER BY b.id LIMIT 500""",
            ((now - timedelta(hours=1)).isoformat(), (now - timedelta(days=180)).isoformat()))
        return [Finding(
            "contract_missing", str(r["id"]), f"Запись №{r['id']} на «{r['title']}» без договора",
            f"Смена {r['starts_at'][:16].replace('T', ' ')}, статус записи: {r['status']}.",
            "Проверьте лог «document hook» и реквизиты сторон; договор создаётся при записи на смену.",
            "critical" if r["status"] == "completed" else None, (r["worker_id"], r["employer_id"]),
            r["shift_id"], r["id"]) for r in rows]

    async def _check_act_unsigned(self, now: datetime) -> list[Finding]:
        rows = await self.db.fetchall(
            """SELECT d.id, d.number, d.worker_id, d.employer_id, d.shift_id, d.booking_id, d.created_at, d.amount
               FROM documents d WHERE d.kind = 'act' AND d.status = 'awaiting' AND d.created_at < ?
               ORDER BY d.id LIMIT 500""",
            ((now - timedelta(days=self.limits.act_unsigned_days)).isoformat(),))
        return [Finding(
            "act_unsigned", str(r["id"]), f"Акт {r['number']} не подписан с {r['created_at'][:10]}",
            f"Сумма {_money(r['amount'])}.", "Напомните сторонам подписать акт в разделе «Документы».",
            None, tuple(u for u in (r["worker_id"], r["employer_id"]) if u), r["shift_id"], r["booking_id"])
            for r in rows]

    async def _check_employer_no_company(self, now: datetime) -> list[Finding]:
        rows = await self.db.fetchall(
            """SELECT u.id, u.full_name, u.company_name FROM users u
               WHERE u.role = 'employer' AND u.verified = 1 AND u.deleted = 0 AND u.blocked = 0
                 AND NOT EXISTS (SELECT 1 FROM companies c WHERE c.user_id = u.id)
                 AND EXISTS (SELECT 1 FROM shifts s WHERE s.employer_id = u.id AND s.created_at >= ?)""",
            ((now - timedelta(days=90)).isoformat(),))
        return [Finding(
            "employer_no_company", str(r["id"]), f"«{r['company_name'] or r['full_name']}» без реквизитов",
            "Компания публикует смены, но реквизиты (ОГРН, банк, подписант) не заполнены.",
            "Попросите заполнить реквизиты в профиле компании; до этого — не подтверждайте новые смены.",
            None, (r["id"],)) for r in rows]

    # --- проверки: уход мимо платформы --------------------------------------------------------------

    async def _check_contacts_in_shift(self, now: datetime) -> list[Finding]:
        rows = await self.db.fetchall(
            """SELECT id, employer_id, title, address, description, starts_at FROM shifts
               WHERE status != 'cancelled' AND (created_at >= ? OR starts_at >= ?)""",
            ((now - timedelta(days=30)).isoformat(), now.isoformat()))
        out = []
        for r in rows:
            kinds = find_contacts(" ".join((r["title"], r["address"], r["description"] or "")))
            if kinds:
                out.append(Finding(
                    "contacts_in_shift", str(r["id"]), f"Смена №{r['id']} «{r['title']}»: {', '.join(kinds)}",
                    f"Смена {r['starts_at'][:16].replace('T', ' ')}. В тексте есть {', '.join(kinds)}.",
                    "Уберите контакты из описания и напомните компании: общение — в приложении, "
                    "прямые договорённости нарушают оферту.", None, (r["employer_id"],), r["id"]))
        return out

    async def _check_pair_gone(self, now: datetime) -> list[Finding]:
        lim = self.limits
        since = (now - timedelta(days=lim.leak_lookback_days + lim.leak_silence_days)).isoformat()
        silence = (now - timedelta(days=lim.leak_silence_days)).isoformat()
        rows = await self.db.fetchall(
            """SELECT b.worker_id, s.employer_id, COUNT(*) AS n, MAX(s.starts_at) AS last_at
               FROM bookings b JOIN shifts s ON s.id = b.shift_id
               WHERE b.status = 'completed' AND s.starts_at >= ?
               GROUP BY b.worker_id, s.employer_id HAVING COUNT(*) >= ? AND MAX(s.starts_at) < ?""",
            (since, lim.leak_min_shifts, silence))
        hits = []
        for r in rows:
            later = await self.db.fetchone(
                """SELECT COUNT(*) AS n FROM shifts WHERE employer_id = ? AND status != 'cancelled'
                   AND starts_at > ?""", (r["employer_id"], r["last_at"]))
            again = await self.db.fetchone(
                """SELECT COUNT(*) AS n FROM bookings b JOIN shifts s ON s.id = b.shift_id
                   WHERE b.worker_id = ? AND s.employer_id = ? AND s.starts_at > ?""",
                (r["worker_id"], r["employer_id"], r["last_at"]))
            alive = await self.db.fetchone(
                "SELECT blocked, deleted FROM users WHERE id = ?", (r["worker_id"],))
            if later["n"] >= 2 and again["n"] == 0 and alive and not alive["blocked"] and not alive["deleted"]:
                hits.append((r, later["n"]))
        names = await self._names([r["worker_id"] for r, _ in hits] + [r["employer_id"] for r, _ in hits])
        return [Finding(
            "pair_gone", f"{r['worker_id']}:{r['employer_id']}",
            f"{names[r['worker_id']]} перестал записываться к «{names[r['employer_id']]}»",
            f"Было {r['n']} смен, последняя {r['last_at'][:10]}; после неё компания опубликовала ещё {later} смен, "
            "а исполнитель не записался ни разу.",
            "Позвоните обеим сторонам: узнайте причину (конфликт, ставка, работают напрямую). "
            "Напомните про условия оферты о прямых договорённостях.", None, (r["worker_id"], r["employer_id"]))
            for r, later in hits]

    async def _check_employer_drop(self, now: datetime) -> list[Finding]:
        lim = self.limits
        cur, prev = (now - timedelta(days=30)).isoformat(), (now - timedelta(days=60)).isoformat()
        rows = await self.db.fetchall(
            """SELECT s.employer_id,
                      SUM(CASE WHEN s.starts_at >= ? AND s.starts_at < ? THEN 1 ELSE 0 END) AS prev_n,
                      SUM(CASE WHEN s.starts_at >= ? AND s.starts_at < ? THEN 1 ELSE 0 END) AS cur_n
               FROM bookings b JOIN shifts s ON s.id = b.shift_id
               WHERE b.status = 'completed' AND s.starts_at >= ? GROUP BY s.employer_id""",
            (prev, cur, cur, now.isoformat(), prev))
        rows = [r for r in rows if r["prev_n"] >= lim.drop_prev_min and r["cur_n"] <= lim.drop_ratio * r["prev_n"]]
        names = await self._names([r["employer_id"] for r in rows])
        return [Finding(
            "employer_drop", str(r["employer_id"]),
            f"«{names[r['employer_id']]}»: {r['cur_n']} смен против {r['prev_n']} месяцем ранее",
            "Выполненные смены за последние 30 дней против предыдущих 30.",
            "Свяжитесь с компанией: сезонность, недовольство качеством или переход на прямые договорённости.",
            None, (r["employer_id"],)) for r in rows]

    # --- проверки: мошенничество --------------------------------------------------------------------

    async def _check_self_dealing(self, now: datetime) -> list[Finding]:
        rows = await self.db.fetchall(
            """SELECT w.id AS worker_id, e.id AS employer_id, w.full_name AS worker_name,
                      COALESCE(e.company_name, e.full_name) AS employer_name,
                      (w.phone = e.phone) AS same_phone, (w.inn = e.inn) AS same_inn,
                      (c.inn IS NOT NULL AND w.inn = c.inn) AS same_company_inn,
                      EXISTS (SELECT 1 FROM payment_methods m WHERE m.user_id = w.id AND m.purpose = 'payout'
                              AND m.status = 'active' AND m.phone IS NOT NULL AND m.phone = e.phone) AS payout_phone
               FROM users w JOIN users e ON e.role = 'employer' AND e.deleted = 0 AND e.id != w.id
               LEFT JOIN companies c ON c.user_id = e.id
               WHERE w.role = 'worker' AND w.deleted = 0
                 AND (w.phone = e.phone OR w.inn = e.inn OR w.inn = c.inn OR EXISTS (
                      SELECT 1 FROM payment_methods m WHERE m.user_id = w.id AND m.purpose = 'payout'
                      AND m.status = 'active' AND m.phone IS NOT NULL AND m.phone = e.phone))""")
        out = []
        for r in rows:
            reasons = [t for t, flag in (("телефон", r["same_phone"]), ("ИНН", r["same_inn"]),
                                         ("ИНН компании", r["same_company_inn"]),
                                         ("телефон для выплат", r["payout_phone"])) if flag]
            deals = await self.db.fetchone(
                """SELECT COUNT(*) AS n FROM bookings b JOIN shifts s ON s.id = b.shift_id
                   WHERE b.worker_id = ? AND s.employer_id = ? AND b.status IN ({})""".format(_in(WORKING)),
                (r["worker_id"], r["employer_id"]))
            out.append(Finding(
                "self_dealing", f"{r['worker_id']}:{r['employer_id']}",
                f"{r['worker_name']} ↔ «{r['employer_name']}»: совпадает {', '.join(reasons)}",
                f"Записей исполнителя к этой компании: {deals['n']}.",
                "Заблокируйте выплаты по паре до проверки; запросите документы. Если подтвердится — блокировка обоих.",
                "critical" if deals["n"] else "warning", (r["worker_id"], r["employer_id"])))
        return out

    async def _check_duplicate_worker(self, now: datetime) -> list[Finding]:
        out = []
        for column, label, severity in (("inn", "ИНН", "critical"), ("phone", "телефон", "warning")):
            rows = await self.db.fetchall(
                f"""SELECT {column} AS value, GROUP_CONCAT(id) AS ids, COUNT(*) AS n FROM users
                    WHERE role = 'worker' AND deleted = 0 AND {column} != ''
                    GROUP BY {column} HAVING COUNT(*) > 1""")
            for r in rows:
                ids = tuple(sorted(int(x) for x in r["ids"].split(",")))
                masked = r["value"][:4] + "…" + r["value"][-2:]
                out.append(Finding(
                    "duplicate_worker", f"{column}:{r['value']}", f"{r['n']} аккаунта исполнителя с одним {label}",
                    f"{label.capitalize()} {masked}, аккаунты: {', '.join(map(str, ids))}.",
                    "Оставьте один аккаунт, остальные заблокируйте; проверьте, не обходит ли человек штрафы.",
                    severity, ids))
        return out

    async def _check_shared_payout(self, now: datetime) -> list[Finding]:
        rows = await self.db.fetchall(
            """SELECT m.phone AS value, GROUP_CONCAT(DISTINCT m.user_id) AS ids, COUNT(DISTINCT m.user_id) AS n
               FROM payment_methods m JOIN users u ON u.id = m.user_id
               WHERE m.purpose = 'payout' AND m.status = 'active' AND m.phone IS NOT NULL AND m.phone != ''
                 AND u.deleted = 0
               GROUP BY m.phone HAVING COUNT(DISTINCT m.user_id) > 1""")
        out = []
        for r in rows:
            ids = tuple(sorted(int(x) for x in r["ids"].split(",")))
            out.append(Finding(
                "shared_payout", f"phone:{r['value']}", f"Один номер СБП для выплат у {r['n']} пользователей",
                f"Номер {r['value'][:5]}…{r['value'][-2:]}, аккаунты: {', '.join(map(str, ids))}.",
                "Приостановите выплаты на этот номер и попросите каждого привязать свой счёт.", None, ids))
        return out

    async def _check_short_shift(self, now: datetime) -> list[Finding]:
        ratio = self.limits.short_shift_ratio
        rows = await self.db.fetchall(
            """SELECT b.id, b.worker_id, s.id AS shift_id, s.employer_id, s.title, s.starts_at,
                      (julianday(s.ends_at) - julianday(s.starts_at)) * 24 AS planned,
                      (julianday(b.checkout_at) - julianday(b.checkin_at)) * 24 AS actual
               FROM bookings b JOIN shifts s ON s.id = b.shift_id
               WHERE b.status = 'completed' AND b.checkin_at IS NOT NULL AND b.checkout_at IS NOT NULL
                 AND s.starts_at >= ?""", ((now - timedelta(days=30)).isoformat(),))
        return [Finding(
            "short_shift", str(r["id"]), f"Запись №{r['id']}: {round(r['actual'], 1)} ч из {round(r['planned'], 1)} ч",
            f"Смена «{r['title']}» {r['starts_at'][:10]} оплачена полностью.",
            "Уточните у заказчика, согласован ли ранний уход; при повторах у пары — проверка на сговор.",
            None, (r["worker_id"], r["employer_id"]), r["shift_id"], r["id"])
            for r in rows if r["planned"] and r["actual"] is not None and r["actual"] < ratio * r["planned"]]

    # --- проверки: деньги ---------------------------------------------------------------------------

    async def _check_payout_stuck(self, now: datetime) -> list[Finding]:
        lim = self.limits
        rows = await self.db.fetchall(
            """SELECT p.id, p.worker_id, p.amount, p.created_at, p.payout_error, p.payout_attempts,
                      b.shift_id, b.id AS booking_id, u.full_name
               FROM payouts p JOIN bookings b ON b.id = p.booking_id JOIN users u ON u.id = p.worker_id
               WHERE p.status = 'pending' AND (p.created_at < ? OR p.payout_error IS NOT NULL)""",
            ((now - timedelta(hours=lim.payout_stuck_hours)).isoformat(),))
        out = []
        for r in rows:
            age = now - datetime.fromisoformat(r["created_at"])
            error = f" Ошибка провайдера: {r['payout_error'][:200]}." if r["payout_error"] else ""
            out.append(Finding(
                "payout_stuck", str(r["id"]), f"{r['full_name']}: {_money(r['amount'])} ждут {age.days} дн.",
                f"Начислено {r['created_at'][:10]}, попыток выплаты: {r['payout_attempts']}.{error}",
                "Проверьте реквизиты исполнителя и статус у провайдера; при ручных выплатах — переведите и "
                "отметьте «выплачено».",
                "critical" if age >= timedelta(days=lim.payout_stuck_critical_days) else None,
                (r["worker_id"],), r["shift_id"], r["booking_id"]))
        return out

    async def _check_payout_over_pay(self, now: datetime) -> list[Finding]:
        rows = await self.db.fetchall(
            """SELECT p.id, p.worker_id, p.amount, s.pay, s.id AS shift_id, b.id AS booking_id, s.employer_id
               FROM payouts p JOIN bookings b ON b.id = p.booking_id JOIN shifts s ON s.id = b.shift_id
               WHERE p.amount > s.pay""")
        return [Finding(
            "payout_over_pay", str(r["id"]), f"Выплата №{r['id']}: {_money(r['amount'])} при оплате смены {_money(r['pay'])}",
            "Начисление больше цены смены.", "Остановите выплату (если ещё не ушла) и найдите источник ошибки.",
            None, (r["worker_id"], r["employer_id"]), r["shift_id"], r["booking_id"]) for r in rows]

    async def _check_payout_missing(self, now: datetime) -> list[Finding]:
        rows = await self.db.fetchall(
            """SELECT b.id, b.worker_id, s.id AS shift_id, s.employer_id, s.title, s.ends_at, s.pay
               FROM bookings b JOIN shifts s ON s.id = b.shift_id
               WHERE b.status = 'completed' AND s.ends_at < ?
                 AND NOT EXISTS (SELECT 1 FROM payouts p WHERE p.booking_id = b.id)
                 AND NOT EXISTS (SELECT 1 FROM disputes d WHERE d.booking_id = b.id AND d.status = 'resolved'
                                 AND COALESCE(d.worker_amount, 0) = 0)
               ORDER BY b.id LIMIT 500""",
            ((now - timedelta(hours=self.limits.payout_missing_hours)).isoformat(),))
        return [Finding(
            "payout_missing", str(r["id"]), f"Запись №{r['id']} «{r['title']}»: нет начисления",
            f"Смена закончилась {r['ends_at'][:16].replace('T', ' ')}, оплата {_money(r['pay'])}.",
            "Создайте начисление вручную после сверки с заказчиком и найдите, на каком шаге оно потерялось.",
            None, (r["worker_id"], r["employer_id"]), r["shift_id"], r["id"]) for r in rows]

    async def _check_balance_mismatch(self, now: datetime) -> list[Finding]:
        rows = await self.db.fetchall(
            """SELECT u.id, COALESCE(b.available, 0) AS available, COALESCE(e.total, 0) AS total,
                      COALESCE(c.company_name, c.full_name) AS name
               FROM (SELECT user_id AS id FROM balances UNION SELECT user_id FROM balance_entries) u
               LEFT JOIN balances b ON b.user_id = u.id
               LEFT JOIN (SELECT user_id, SUM(amount) AS total FROM balance_entries GROUP BY user_id) e
                    ON e.user_id = u.id
               LEFT JOIN users c ON c.id = u.id
               WHERE COALESCE(b.available, 0) != COALESCE(e.total, 0)""")
        return [Finding(
            "balance_mismatch", str(r["id"]), f"«{r['name'] or r['id']}»: баланс {_money(r['available'])}, "
            f"по операциям {_money(r['total'])}",
            f"Расхождение {_money(r['available'] - r['total'])}.",
            "Сверьте операции компании и выписку; исправьте корректирующей операцией (adjustment) с комментарием.",
            None, (r["id"],)) for r in rows]

    async def _check_deposit_unsettled(self, now: datetime) -> list[Finding]:
        rows = await self.db.fetchall(
            """SELECT d.id, d.shift_id, d.employer_id, d.amount, s.title, s.ends_at
               FROM escrow_deposits d JOIN shifts s ON s.id = d.shift_id
               WHERE d.status = 'succeeded' AND s.ends_at < ?""",
            ((now - timedelta(days=self.limits.deposit_unsettled_days)).isoformat(),))
        return [Finding(
            "deposit_unsettled", str(r["id"]), f"Депозит смены «{r['title']}» не рассчитан",
            f"{_money(r['amount'])}, смена закончилась {r['ends_at'][:10]}.",
            "Проверьте открытые споры и задачу расчёта (settled); при необходимости рассчитайте вручную.",
            None, (r["employer_id"],), r["shift_id"]) for r in rows]

    async def _check_dispute_open(self, now: datetime) -> list[Finding]:
        lim = self.limits
        rows = await self.db.fetchall(
            """SELECT d.id, d.booking_id, d.reason, d.created_at, b.worker_id, s.employer_id, s.id AS shift_id,
                      s.title, s.pay
               FROM disputes d JOIN bookings b ON b.id = d.booking_id JOIN shifts s ON s.id = b.shift_id
               WHERE d.status = 'open' AND d.created_at < ?""",
            ((now - timedelta(hours=lim.dispute_open_hours)).isoformat(),))
        out = []
        for r in rows:
            age = now - datetime.fromisoformat(r["created_at"])
            out.append(Finding(
                "dispute_open", str(r["id"]), f"Спор №{r['id']} по «{r['title']}» открыт {age.days} дн.",
                f"Оплата смены {_money(r['pay'])}, причина: {r['reason']}.",
                "Свяжитесь со сторонами и вынесите решение в разделе «Споры».",
                "critical" if age >= timedelta(days=lim.dispute_critical_days) else None,
                (r["worker_id"], r["employer_id"]), r["shift_id"], r["booking_id"]))
        return out

    async def _check_topup_waiting(self, now: datetime) -> list[Finding]:
        rows = await self.db.fetchall(
            """SELECT t.id, t.user_id, t.amount, t.number, t.created_at, COALESCE(u.company_name, u.full_name) AS name
               FROM topups t JOIN users u ON u.id = t.user_id
               WHERE t.status = 'awaiting' AND t.created_at < ?""",
            ((now - timedelta(days=self.limits.topup_waiting_days)).isoformat(),))
        return [Finding(
            "topup_waiting", str(r["id"]), f"Счёт {r['number']} «{r['name']}» на {_money(r['amount'])}",
            f"Выставлен {r['created_at'][:10]}, оплата не подтверждена.",
            "Сверьте выписку банка: если деньги пришли — подтвердите пополнение, если нет — напомните компании.",
            None, (r["user_id"],)) for r in rows]

    # --- проверки: операционка ----------------------------------------------------------------------

    async def _check_employer_pending(self, now: datetime) -> list[Finding]:
        rows = await self.db.fetchall(
            """SELECT u.id, COALESCE(u.company_name, u.full_name) AS name, u.created_at, c.source FROM users u
               JOIN companies c ON c.user_id = u.id
               WHERE u.role = 'employer' AND u.verified = 0 AND u.blocked = 0 AND u.deleted = 0 AND u.created_at < ?""",
            ((now - timedelta(hours=self.limits.employer_pending_hours)).isoformat(),))
        return [Finding(
            "employer_pending", str(r["id"]), f"«{r['name']}» ждёт проверки с {r['created_at'][:10]}",
            "Реквизиты " + ("сверены с ЕГРЮЛ/ЕГРИП." if r["source"] == "registry" else "введены вручную — сверьте."),
            "Проверьте компанию (/pending в боте или вкладка «Компании») и подтвердите либо отклоните.",
            None, (r["id"],)) for r in rows]

    async def _check_support_unanswered(self, now: datetime) -> list[Finding]:
        rows = await self.db.fetchall(
            """SELECT t.id, t.user_id, t.subject, t.updated_at FROM support_tickets t
               WHERE t.status = 'open' AND t.updated_at < ?""",
            ((now - timedelta(hours=self.limits.support_unanswered_hours)).isoformat(),))
        return [Finding(
            "support_unanswered", str(r["id"]), f"Обращение №{r['id']}: «{r['subject'][:80]}»",
            f"Ждёт ответа с {r['updated_at'][:16].replace('T', ' ')}.",
            "Ответьте в боте (reply на пересланное обращение) или через API поддержки.", None, (r["user_id"],))
            for r in rows]

    async def _check_unfilled_soon(self, now: datetime) -> list[Finding]:
        rows = await self.db.fetchall(
            """SELECT s.id, s.employer_id, s.title, s.starts_at, s.slots,
                      (SELECT COUNT(*) FROM bookings b WHERE b.shift_id = s.id
                       AND b.status IN ('booked', 'checked_in')) AS taken
               FROM shifts s WHERE s.status = 'open' AND s.starts_at > ? AND s.starts_at <= ?""",
            (now.isoformat(), (now + timedelta(hours=self.limits.unfilled_soon_hours)).isoformat()))
        return [Finding(
            "unfilled_soon", str(r["id"]), f"Смена №{r['id']} «{r['title']}»: {r['taken']} из {r['slots']}",
            f"Начало {r['starts_at'][:16].replace('T', ' ')}.",
            "Сделайте рассылку исполнителям города или предложите компании поднять оплату.",
            "warning" if r["taken"] == 0 else None, (r["employer_id"],), r["id"])
            for r in rows if r["taken"] < r["slots"]]

    async def _check_guarantee_gap(self, now: datetime) -> list[Finding]:
        rows = await self.db.fetchall(
            """SELECT s.id, s.employer_id, s.title, s.starts_at, s.slots,
                      (SELECT COUNT(*) FROM bookings b WHERE b.shift_id = s.id
                       AND b.status IN ('booked', 'checked_in', 'checked_out', 'completed')) AS taken
               FROM shifts s WHERE s.guarantee = 1 AND s.status = 'open' AND s.starts_at > ? AND s.starts_at <= ?""",
            ((now - timedelta(hours=2)).isoformat(),
             (now + timedelta(hours=self.limits.guarantee_gap_hours)).isoformat()))
        out = []
        for r in rows:
            if r["taken"] >= r["slots"]:
                continue
            started = r["starts_at"] <= now.isoformat()
            out.append(Finding(
                "guarantee_gap", str(r["id"]),
                f"Смена №{r['id']} «{r['title']}»: {r['taken']} из {r['slots']} при гарантии выхода",
                f"Начало {r['starts_at'][:16].replace('T', ' ')}" + (" — смена уже идёт." if started else "."),
                "Найдите замену вручную (повторная рассылка, звонок «Надёжным»). Если не получится — верните "
                "компании плату за гарантию по незакрытым местам.",
                None if started else "warning", (r["employer_id"],), r["id"]))
        return out

    async def _check_tariff_low_balance(self, now: datetime) -> list[Finding]:
        rows = await self.db.fetchall(
            """SELECT u.id, u.company_name, u.full_name, u.tariff, u.tariff_points, u.tariff_until,
                      COALESCE(b.available, 0) AS available
               FROM users u LEFT JOIN balances b ON b.user_id = u.id
               WHERE u.tariff != 'start' AND u.tariff_until IS NOT NULL AND u.tariff_until <= ?
                 AND (u.tariff_next IS NULL OR u.tariff_next != 'start')
                 AND NOT EXISTS (SELECT 1 FROM payment_methods m WHERE m.id = u.autopay_method_id
                                 AND m.status = 'active')""",
            ((now + timedelta(days=self.limits.tariff_renew_days)).isoformat(),))
        out = []
        for r in rows:
            plan = pricing.tariff(r["tariff"])
            need = pricing.with_vat(plan.price(max(r["tariff_points"] or 1, 1)), self.vat_pct)
            if r["available"] >= need:
                continue
            out.append(Finding(
                "tariff_low_balance", str(r["id"]),
                f"{r['company_name'] or r['full_name']}: тариф «{plan.title}» до {r['tariff_until'][:10]}",
                f"На балансе {_money(r['available'])}, на продление нужно {_money(need)}.",
                "Напомните компании пополнить баланс или предложите перейти на подходящий тариф.",
                None, (r["id"],)))
        return out

    # --- проверки: качество -------------------------------------------------------------------------

    async def _check_unreliable_worker(self, now: datetime) -> list[Finding]:
        rows = await self.db.fetchall(
            f"""SELECT u.id, u.full_name, u.strikes,
                       SUM(CASE WHEN b.status = 'no_show' THEN 1 ELSE 0 END) AS no_show,
                       SUM(CASE WHEN b.status = 'late_cancel' THEN 1 ELSE 0 END) AS late
                FROM bookings b JOIN shifts s ON s.id = b.shift_id JOIN users u ON u.id = b.worker_id
                WHERE b.status IN ({_in(FAILED)}) AND s.starts_at >= ? AND u.blocked = 0 AND u.deleted = 0
                GROUP BY u.id HAVING COUNT(*) >= ?""",
            ((now - timedelta(days=30)).isoformat(), self.limits.unreliable_failures))
        return [Finding(
            "unreliable_worker", str(r["id"]), f"{r['full_name']}: {r['no_show']} невыходов, {r['late']} поздних отмен",
            f"За 30 дней. Штрафов: {r['strikes']}.",
            "Поговорите с исполнителем; при повторе — ограничьте запись на смены или заблокируйте.",
            None, (r["id"],)) for r in rows]

    async def _check_low_rating(self, now: datetime) -> list[Finding]:
        lim = self.limits
        rows = await self.db.fetchall(
            """SELECT id, role, full_name, company_name, rating_sum, rating_count FROM users
               WHERE deleted = 0 AND blocked = 0 AND rating_count >= ? AND rating_sum < ? * rating_count""",
            (lim.low_rating_min_count, lim.low_rating))
        return [Finding(
            "low_rating", str(r["id"]),
            f"{r['company_name'] or r['full_name']}: рейтинг {r['rating_sum'] / r['rating_count']:.1f}",
            f"{'Компания' if r['role'] == 'employer' else 'Исполнитель'}, оценок: {r['rating_count']}.",
            "Прочитайте последние оценки и споры; поговорите с пользователем о причинах.", None, (r["id"],))
            for r in rows]

    # --- проверки: приложения ---------------------------------------------------------------------

    async def _check_app_crash(self, now: datetime) -> list[Finding]:
        from .crashes import KIND_TITLES, frames

        rows = await self.db.fetchall(
            """SELECT id, platform, kind, title, stack, app_version, first_version, count, last_seen, user_id
               FROM crash_reports WHERE status = 'new' AND last_seen >= ?
               ORDER BY count DESC, id LIMIT 100""", ((now - timedelta(days=self.limits.crash_days)).isoformat(),))
        out = []
        for r in rows:
            platform = "iOS" if r["platform"] == "ios" else "Android"
            top = "; ".join(frames(r["stack"])[:3])
            versions = r["app_version"] if r["first_version"] in ("", r["app_version"]) else (
                f"{r['first_version']} … {r['app_version']}")
            out.append(Finding(
                "app_crash", str(r["id"]), f"{platform} {r['app_version'] or ''}: {r['title'][:120]}".replace("  ", " "),
                f"{KIND_TITLES.get(r['kind'], r['kind'])}: {r['count']} раз, версии {versions or '—'}, последнее "
                f"{r['last_seen'][:16].replace('T', ' ')}." + (f" Стек: {top[:300]}" if top else ""),
                "Откройте отчёт в админке (GET /api/v1/admin/crashes/" + str(r["id"]) + "), исправьте и выпустите "
                "обновление; затем отметьте «Исправлено» — если падение вернётся в новой версии, откроется снова.",
                "critical" if r["count"] >= self.limits.crash_critical_count else None,
                (r["user_id"],) if r["user_id"] else ()))
        return out

