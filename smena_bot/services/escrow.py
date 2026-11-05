"""Безопасная сделка: оплата смены заранее, выплата после подтверждения, споры, возврат остатка.

Жизненный цикл денег по смене:

1. Работодатель оплачивает фонд смены (pay × slots + комиссия) — депозит `pending` → `succeeded`,
   смена получает отметку `funded` и появляется в поиске (при `escrow_required`).
2. Исполнитель записался — его доля зарезервирована («Оплата гарантирована»).
3. Работодатель подтверждает выполнение (или молчит `auto_confirm_after_h` часов) → начисление
   `payouts` → автоматическая выплата исполнителю по СБП через провайдера.
4. Любая сторона может открыть спор: деньги замораживаются до решения администратора
   (всё исполнителю / всё работодателю / поровну или любая сумма).
5. Когда смена закрыта и сроки споров прошли — остаток депозита возвращается работодателю.

Состояние брони в сделке вычисляется из записи, начисления и спора — отдельной таблицы нет.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..clock import Clock
from ..config import Settings
from ..db import Database
from ..models import Booking, Deposit, Dispute, Payout, Shift, User
from .bookings import ACTIVE, BookingService
from .errors import ConflictError, DomainError, NotFoundError, PermissionDeniedError
from .payments import CANCELLED, PENDING, SUCCEEDED, PaymentError, PaymentProvider
from .pricing import Breakdown, Options, Rates, Worked, actual, flat_rates
from .pricing import quote as price_quote
from .shifts import ShiftService
from .users import UserService
from .wallet import credit_balance, debit_balance, payment_card, payout_destination

FUNDING_SOURCES = ("checkout", "card", "balance")

log = logging.getLogger(__name__)

WORKER_REASONS = {
    "wrong_no_show": "Невыход отмечен ошибочно",
    "not_confirmed": "Работодатель не подтверждает смену",
    "conditions": "Условия не соответствуют описанию",
    "other": "Другое",
}
EMPLOYER_REASONS = {
    "not_worked": "Исполнитель не работал или ушёл раньше",
    "poor_quality": "Работа выполнена плохо",
    "other": "Другое",
}
MIN_COMMENT, MAX_COMMENT = 10, 1000
WORKER_DISPUTABLE = ("checked_in", "checked_out", "no_show")
EMPLOYER_DISPUTABLE = ("checked_in", "checked_out")


Quote = Breakdown  # фонд оплаты (amount), всё, что берёт сервис (fee, с НДС), итого (total)


@dataclass(frozen=True)
class Funding:
    """Оплата смены глазами работодателя."""

    shift: Shift
    quote: Breakdown          # сколько платить сейчас (или сколько заплачено — по ставкам депозита)
    deposit: Deposit | None
    required: bool
    charged: Breakdown | None = None   # фактическая цена после расчёта по смене

    @property
    def status(self) -> str:
        if self.shift.funded:
            return "settled" if self.deposit and self.deposit.status == "settled" else "funded"
        if self.deposit and self.deposit.status == PENDING:
            return "pending"
        return "unfunded"


@dataclass(frozen=True)
class BookingEscrow:
    """Деньги по одной записи: held — зарезервированы, disputed — заморожены спором,
    released — начислены к выплате, paid — выплачены, refunded — возвращены работодателю
    по решению спора, returned — запись не состоялась, доля вернётся работодателю."""

    status: str
    amount: int
    release_at: datetime | None
    payout_status: str | None
    payout_error: str | None


@dataclass(frozen=True)
class DisputeView:
    dispute: Dispute
    booking: Booking
    shift: Shift
    worker: User | None
    employer: User | None


class EscrowService:
    documents = None  # DocumentService — назначается в Services.build
    team = None       # TeamService — ставка «своя команда» при расчёте и начисления
    billing = None    # BillingService — ставки тарифа компании
    receipts = None   # ReceiptService — чеки 54-ФЗ на комиссию сервиса

    def __init__(self, db: Database, clock: Clock, settings: Settings, users: UserService,
                 shifts: ShiftService, bookings: BookingService, provider: PaymentProvider | None) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings
        self.users = users
        self.shifts = shifts
        self.bookings = bookings
        self.provider = provider

    @property
    def enabled(self) -> bool:
        return self.settings.escrow_enabled and self.provider is not None

    def _provider(self) -> PaymentProvider:
        if not self.enabled:
            raise DomainError("Безопасная сделка не подключена.")
        return self.provider

    # --- оплата смены --------------------------------------------------------------------
    @staticmethod
    def options(shift: Shift) -> Options:
        return Options(guarantee=shift.guarantee, urgent=shift.urgent, insurance=shift.insurance,
                       audience=shift.audience)

    async def rates(self, shift: Shift) -> Rates:
        if self.billing is None or not self.settings.tariffs_enabled:
            return flat_rates(self.settings.escrow_fee_pct)
        return self.billing.rates(await self.users.get(shift.employer_id))

    async def quote(self, shift: Shift) -> Breakdown:
        """Цена смены по текущему тарифу компании: резерв по максимальной ставке."""
        return price_quote(shift.pay, shift.slots, self.options(shift), await self.rates(shift))

    @staticmethod
    def _terms(deposit: Deposit) -> tuple[Rates, Options] | None:
        """Ставки и опции, зафиксированные при оплате. None — депозит единой комиссии (PRICING=flat)."""
        if not deposit.rates:
            return None
        data = json.loads(deposit.rates)
        return Rates.from_json(data.get("rates"), flat_rates(0)), Options(**data.get("options", {}))

    async def deposit_for(self, shift_id: int) -> Deposit | None:
        """Актуальный депозит смены: живой, а если таких нет — последний отменённый."""
        row = await self.db.fetchone(
            "SELECT * FROM escrow_deposits WHERE shift_id = ? ORDER BY status = 'cancelled', id DESC LIMIT 1",
            (shift_id,),
        )
        return Deposit.from_row(row) if row else None

    async def funding(self, shift: Shift) -> Funding:
        deposit = await self.deposit_for(shift.id)
        terms = self._terms(deposit) if deposit and deposit.status != "cancelled" else None
        quote = price_quote(shift.pay, shift.slots, terms[1], terms[0]) if terms else await self.quote(shift)
        charged = None
        if deposit and deposit.status == "settled" and terms:
            charged = actual(await self._worked(shift), terms[1], terms[0])
        return Funding(shift, quote, deposit, self.settings.funding_required, charged)

    async def _worked(self, shift: Shift) -> list[Worked]:
        rows = await self.db.fetchall(
            """SELECT p.amount, p.worker_id FROM payouts p JOIN bookings b ON b.id = p.booking_id
               WHERE b.shift_id = ? ORDER BY p.id""", (shift.id,))
        worked = []
        for r in rows:
            team = await self.team.is_team(shift.employer_id, r["worker_id"], shift.starts_at) if self.team else False
            worked.append(Worked(r["amount"], team))
        return worked

    async def _own_shift(self, employer_id: int, shift_id: int) -> Shift:
        shift = await self.shifts.require(shift_id)
        if shift.employer_id != employer_id:
            raise NotFoundError("Смена не найдена.")
        return shift

    async def start_funding(self, employer_id: int, shift_id: int, *, source: str = "checkout",
                            method_id: int | None = None) -> tuple[Funding, bool]:
        """Оплатить смену: на странице платёжного партнёра (checkout), сохранённой картой (card)
        или с баланса компании (balance). Повторный вызов checkout возвращает ту же ссылку на оплату.
        Второй элемент — True, если оплата прошла сразу (смену пора показать исполнителям)."""
        provider = self._provider()
        if source not in FUNDING_SOURCES:
            raise DomainError("Неизвестный способ оплаты.")
        shift = await self._own_shift(employer_id, shift_id)
        if shift.funded:
            raise ConflictError("Смена уже оплачена.")
        if shift.status != "open":
            raise ConflictError("Смена отменена или закрыта — оплата не нужна.")
        if shift.starts_at <= self.clock.now():
            raise ConflictError("Смена уже началась — оплатить её нельзя.")
        existing = await self.deposit_for(shift.id)
        if existing and existing.status == PENDING:
            existing, funded = await self._sync(existing)
            if funded:
                return await self.funding(await self.shifts.require(shift.id)), funded
            if existing.status == PENDING and source == "checkout" and existing.source == "checkout":
                return await self.funding(await self.shifts.require(shift.id)), False
            if existing.status == PENDING:
                # Сменили способ оплаты: прошлую попытку нужно отменить, иначе деньги спишутся дважды.
                try:
                    result = await provider.cancel_payment(existing.provider_payment_id,
                                                           idempotence_key=f"cancel-{existing.id}")
                except PaymentError:
                    result = None
                if result is None or result.status == PENDING:
                    raise ConflictError("Предыдущая оплата ещё не завершена. Завершите её на странице оплаты "
                                        "или подождите, пока платёжный сервис её отменит.")
                existing, funded = await self._apply(existing, result.status)
                if funded:
                    return await self.funding(await self.shifts.require(shift.id)), funded
        quote = await self.quote(shift)
        rates = await self.rates(shift)
        # Единая комиссия (flat) считается по-старому; тарифы — фиксируем ставки и опции на момент оплаты.
        terms = (json.dumps({"rates": rates.to_json(), "options": self.options(shift).__dict__}, ensure_ascii=False)
                 if rates.tariff != "flat" else None)
        now = self.clock.now().isoformat()
        if source == "balance":
            return await self._fund_from_balance(employer_id, shift, quote, now, terms)
        card = await payment_card(self.db, employer_id, method_id) if source == "card" else None
        attempt = (await self.db.fetchone("SELECT COUNT(*) AS n FROM escrow_deposits WHERE shift_id = ?",
                                          (shift.id,)))["n"] + 1
        result = await provider.create_payment(
            total=quote.total, payout_amount=quote.amount,
            description=f"НаСмену: оплата смены №{shift.id} «{shift.title}»",
            idempotence_key=f"deposit-{shift.id}-{attempt}",
            metadata={"shift_id": str(shift.id), "employer_id": str(employer_id)},
            payment_method_id=card.token if card else None,
        )
        deposit_id = await self.db.execute(
            """INSERT INTO escrow_deposits (shift_id, employer_id, amount, fee, status, provider,
                   provider_payment_id, provider_deal_id, confirmation_url, source, method_id, created_at, rates)
               VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?)""",
            (shift.id, employer_id, quote.amount, quote.fee, provider.name, result.id, result.deal_id,
             result.confirmation_url, source, card.id if card else None, now, terms),
        )
        deposit, funded = await self._apply(await self._deposit(deposit_id), result.status)
        return await self.funding(await self.shifts.require(shift.id)), funded

    async def _fund_from_balance(self, employer_id: int, shift: Shift, quote: Breakdown, now: str,
                                 terms: str | None = None) -> tuple[Funding, bool]:
        if not await debit_balance(self.db, now, employer_id, quote.total, kind="funding", shift_id=shift.id,
                                   comment=f"Оплата смены №{shift.id}"):
            row = await self.db.fetchone("SELECT available FROM balances WHERE user_id = ?", (employer_id,))
            available = row["available"] if row else 0
            raise ConflictError(f"На балансе недостаточно денег: нужно {quote.total} ₽, доступно {available} ₽. "
                                "Пополните баланс по счёту или оплатите картой.")
        try:
            deposit_id = await self.db.execute(
                """INSERT INTO escrow_deposits (shift_id, employer_id, amount, fee, status, provider, source,
                       created_at, rates) VALUES (?, ?, ?, ?, 'pending', 'balance', 'balance', ?, ?)""",
                (shift.id, employer_id, quote.amount, quote.fee, now, terms),
            )
        except sqlite3.IntegrityError:
            # Параллельная оплата той же смены успела раньше — возвращаем списанное.
            await credit_balance(self.db, now, employer_id, quote.total, kind="adjustment", shift_id=shift.id,
                                 comment=f"Повторная оплата смены №{shift.id} отменена")
            raise ConflictError("Смена уже оплачивается.") from None
        _, funded = await self._apply(await self._deposit(deposit_id), SUCCEEDED)
        return await self.funding(await self.shifts.require(shift.id)), funded

    async def refresh_funding(self, employer_id: int, shift_id: int) -> tuple[Funding, bool]:
        """Экран оплаты опрашивает статус, пока пользователь платит в браузере."""
        shift = await self._own_shift(employer_id, shift_id)
        deposit = await self.deposit_for(shift.id)
        funded = False
        if deposit and deposit.status == PENDING and self.enabled:
            _, funded = await self._sync(deposit)
        return await self.funding(await self.shifts.require(shift.id)), funded

    async def _deposit(self, deposit_id: int) -> Deposit:
        return Deposit.from_row(await self.db.fetchone("SELECT * FROM escrow_deposits WHERE id = ?", (deposit_id,)))

    async def _sync(self, deposit: Deposit) -> tuple[Deposit, bool]:
        try:
            result = await self._provider().get_payment(deposit.provider_payment_id)
        except PaymentError:
            return deposit, False
        return await self._apply(deposit, result.status)

    async def _apply(self, deposit: Deposit, status: str) -> tuple[Deposit, bool]:
        """Перенос статуса платежа в базу. Срабатывает один раз даже при гонке вебхука и опроса."""
        now = self.clock.now().isoformat()
        funded = False
        if status == SUCCEEDED:
            changed = await self.db.execute_rowcount(
                "UPDATE escrow_deposits SET status = 'succeeded', paid_at = ?, confirmation_url = NULL "
                "WHERE id = ? AND status = 'pending'", (now, deposit.id))
            if changed == 1:
                funded = await self.db.execute_rowcount(
                    "UPDATE shifts SET funded = 1 WHERE id = ? AND funded = 0 AND status = 'open'",
                    (deposit.shift_id,)) == 1
                if funded:
                    await self.shifts.mark_published(deposit.shift_id)
                log.info("shift %s funded: deposit %s, %s ₽", deposit.shift_id, deposit.id, deposit.total)
                if self.receipts is not None and deposit.source != "balance":
                    await self.receipts.enqueue(
                        source="deposit", ref_id=deposit.id, kind="payment", payment_id=deposit.provider_payment_id,
                        user_id=deposit.employer_id, amount=deposit.fee,
                        description=f"Услуги сервиса НаСмену: подбор исполнителей, смена №{deposit.shift_id}")
        elif status == CANCELLED:
            await self.db.execute(
                "UPDATE escrow_deposits SET status = 'cancelled', confirmation_url = NULL "
                "WHERE id = ? AND status = 'pending'", (deposit.id,))
        return await self._deposit(deposit.id), funded

    async def handle_webhook(self, payment_id: str) -> Shift | None:
        """Уведомление провайдера. Телу не верим: статус перепроверяем запросом к провайдеру.
        Возвращает смену, если она только что стала оплаченной."""
        if not self.enabled or not payment_id:
            return None
        row = await self.db.fetchone("SELECT * FROM escrow_deposits WHERE provider_payment_id = ?", (payment_id,))
        if row is None:
            return None
        _, funded = await self._sync(Deposit.from_row(row))
        return await self.shifts.require(row["shift_id"]) if funded else None

    async def sync_pending(self) -> list[Shift]:
        """Фоновая задача: опрос неоплаченных депозитов (если вебхук потерялся)."""
        if not self.enabled:
            return []
        rows = await self.db.fetchall("SELECT * FROM escrow_deposits WHERE status = 'pending' ORDER BY id LIMIT 50")
        funded = []
        for row in rows:
            deposit = Deposit.from_row(row)
            shift = await self.shifts.require(deposit.shift_id)
            if shift.status != "open" or shift.starts_at <= self.clock.now():
                # Смену отменили или она началась без оплаты — прекращаем ожидание платежа.
                try:
                    result = await self._provider().cancel_payment(
                        deposit.provider_payment_id, idempotence_key=f"cancel-{deposit.id}")
                except PaymentError:
                    continue
                await self._apply(deposit, result.status if result.status != PENDING else CANCELLED)
                continue
            _, became = await self._sync(deposit)
            if became:
                funded.append(await self.shifts.require(deposit.shift_id))
        return funded

    # --- состояние записи ------------------------------------------------------------------
    async def dispute_for(self, booking_id: int) -> Dispute | None:
        row = await self.db.fetchone("SELECT * FROM disputes WHERE booking_id = ?", (booking_id,))
        return Dispute.from_row(row) if row else None

    async def _payout_for(self, booking_id: int) -> Payout | None:
        row = await self.db.fetchone("SELECT * FROM payouts WHERE booking_id = ?", (booking_id,))
        return Payout.from_row(row) if row else None

    def release_at(self, shift: Shift) -> datetime:
        return shift.ends_at + timedelta(hours=self.settings.auto_confirm_after_h)

    def dispute_until(self, shift: Shift, role: str) -> datetime:
        if role == "employer":
            return self.release_at(shift)  # после автоподтверждения деньги уже у исполнителя
        return shift.ends_at + timedelta(hours=self.settings.dispute_window_h)

    async def booking_escrow(self, booking: Booking, shift: Shift) -> BookingEscrow | None:
        if not shift.funded:
            return None
        dispute = await self.dispute_for(booking.id)
        payout = await self._payout_for(booking.id)
        release_at = None
        if dispute and dispute.status == "open":
            status = "disputed"
        elif payout:
            status = "paid" if payout.status == "paid" else "released"
        elif booking.status in ACTIVE:
            status = "held"
            release_at = self.release_at(shift)
        elif booking.status == "completed":
            status = "refunded"
        else:
            status = "returned"
        return BookingEscrow(
            status=status, amount=payout.amount if payout else shift.pay, release_at=release_at,
            payout_status=payout.status if payout else None,
            payout_error=payout.payout_error if payout and payout.status == "pending" else None,
        )

    async def can_dispute(self, booking: Booking, shift: Shift, role: str) -> bool:
        try:
            await self._check_disputable(booking, shift, role)
        except DomainError:
            return False
        return True

    async def _check_disputable(self, booking: Booking, shift: Shift, role: str) -> None:
        allowed = WORKER_DISPUTABLE if role == "worker" else EMPLOYER_DISPUTABLE
        if await self.dispute_for(booking.id):
            raise ConflictError("Спор по этой записи уже открыт.")
        if booking.status not in allowed:
            raise ConflictError("По этой записи спор открыть нельзя: смена не состоялась или уже подтверждена.")
        if await self._payout_for(booking.id):
            raise ConflictError("Смена уже подтверждена — оплата начислена исполнителю.")
        now = self.clock.now()
        if now < shift.starts_at:
            raise DomainError("Спор можно открыть после начала смены.")
        if now >= self.dispute_until(shift, role):
            raise DomainError("Срок для открытия спора истёк.")

    # --- споры -----------------------------------------------------------------------------
    async def open_dispute(self, user_id: int, booking_id: int, reason: str, comment: str) -> DisputeView:
        user = await self.users.require(user_id)
        booking = await self.bookings.require(booking_id)
        shift = await self.shifts.require(booking.shift_id)
        if user.is_worker and booking.worker_id == user_id:
            role, reasons = "worker", WORKER_REASONS
        elif user.is_employer and shift.employer_id == user_id:
            role, reasons = "employer", EMPLOYER_REASONS
        else:
            raise NotFoundError("Запись не найдена.")
        if reason not in reasons:
            raise DomainError("Выберите причину спора из списка.")
        comment = comment.strip()
        if not MIN_COMMENT <= len(comment) <= MAX_COMMENT:
            raise DomainError(f"Опишите ситуацию: от {MIN_COMMENT} до {MAX_COMMENT} символов.")
        await self._check_disputable(booking, shift, role)
        cur = await self.db.conn.execute(
            """INSERT OR IGNORE INTO disputes (booking_id, opened_by, opened_role, reason, comment, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (booking.id, user_id, role, reason, comment, self.clock.now().isoformat()),
        )
        await self.db.conn.commit()
        if cur.rowcount != 1:
            raise ConflictError("Спор по этой записи уже открыт.")
        log.info("dispute %s opened by %s (%s) on booking %s", cur.lastrowid, user_id, role, booking.id)
        return await self.require_dispute(cur.lastrowid)

    async def require_dispute(self, dispute_id: int) -> DisputeView:
        row = await self.db.fetchone("SELECT * FROM disputes WHERE id = ?", (dispute_id,))
        if row is None:
            raise NotFoundError("Спор не найден.")
        dispute = Dispute.from_row(row)
        booking = await self.bookings.require(dispute.booking_id)
        shift = await self.shifts.require(booking.shift_id)
        worker = await self.db.fetchone("SELECT * FROM users WHERE id = ?", (booking.worker_id,))
        employer = await self.db.fetchone("SELECT * FROM users WHERE id = ?", (shift.employer_id,))
        return DisputeView(dispute, booking, shift, User.from_row(worker) if worker else None,
                           User.from_row(employer) if employer else None)

    async def list_disputes(self, status: str = "open", limit: int = 50) -> list[DisputeView]:
        if status == "all":
            rows = await self.db.fetchall("SELECT id FROM disputes ORDER BY id DESC LIMIT ?", (limit,))
        else:
            rows = await self.db.fetchall(
                "SELECT id FROM disputes WHERE status = ? ORDER BY created_at, id LIMIT ?", (status, limit))
        return [await self.require_dispute(r["id"]) for r in rows]

    async def open_disputes_count(self) -> int:
        row = await self.db.fetchone("SELECT COUNT(*) AS n FROM disputes WHERE status = 'open'")
        return row["n"]

    async def resolve_dispute(self, admin_id: int, dispute_id: int, worker_amount: int, comment: str) -> DisputeView:
        """Решение администратора: сколько из оплаты смены получает исполнитель (0…pay).
        Остаток вернётся работодателю при расчёте по смене."""
        if admin_id not in self.settings.admin_ids:
            raise PermissionDeniedError("Недостаточно прав.")
        view = await self.require_dispute(dispute_id)
        shift, booking = view.shift, view.booking
        if view.dispute.status != "open":
            raise ConflictError("Спор уже решён.")
        if not 0 <= worker_amount <= shift.pay:
            raise DomainError(f"Сумма исполнителю — от 0 до {shift.pay} ₽.")
        comment = comment.strip()[:MAX_COMMENT]
        resolution = "worker" if worker_amount == shift.pay else "employer" if worker_amount == 0 else "split"
        now = self.clock.now().isoformat()
        changed = await self.db.execute_rowcount(
            """UPDATE disputes SET status = 'resolved', resolution = ?, worker_amount = ?, resolution_comment = ?,
                   resolved_by = ?, resolved_at = ? WHERE id = ? AND status = 'open'""",
            (resolution, worker_amount, comment, admin_id, now, dispute_id),
        )
        if changed != 1:
            raise ConflictError("Спор уже решён.")
        if booking.status != "completed":
            await self.db.execute("UPDATE bookings SET status = 'completed' WHERE id = ?", (booking.id,))
        if booking.status == "no_show" and worker_amount > 0:
            # Невыход оказался ошибочным — снимаем штраф.
            await self.db.execute("UPDATE users SET strikes = MAX(strikes - 1, 0) WHERE id = ?", (booking.worker_id,))
        if worker_amount > 0 and self.team is not None:
            await self.team.accrue(booking.id, booking.worker_id, worker_amount)
            await self.team.on_completed(booking.id)
        elif worker_amount > 0:
            await self.db.execute(
                "INSERT OR IGNORE INTO payouts (booking_id, worker_id, amount, created_at) VALUES (?, ?, ?, ?)",
                (booking.id, booking.worker_id, worker_amount, now),
            )
        if worker_amount > 0 and self.documents is not None:
            await self.documents.safe(self.documents.on_completed, booking.id, "dispute")
        log.info("dispute %s resolved by %s: worker gets %s of %s", dispute_id, admin_id, worker_amount, shift.pay)
        return await self.require_dispute(dispute_id)

    # --- выплаты ---------------------------------------------------------------------------
    async def execute_payouts(self, booking_id: int | None = None, limit: int = 20) -> list[int]:
        """Автоматические выплаты по оплаченным сменам. Возвращает id выплат, ставших `paid`.
        Неудачные попытки копятся; после payout_max_attempts выплату делает администратор вручную."""
        if not self.enabled:
            return []
        sql = """SELECT p.*, s.id AS s_id FROM payouts p JOIN bookings b ON b.id = p.booking_id
                 JOIN shifts s ON s.id = b.shift_id
                 WHERE p.status = 'pending' AND s.funded = 1 AND p.payout_attempts < ?
                   AND (p.available_at IS NULL OR p.available_at <= ?)"""
        params: list = [self.settings.payout_max_attempts, self.clock.now().isoformat()]
        if booking_id is not None:
            sql += " AND p.booking_id = ?"
            params.append(booking_id)
        rows = await self.db.fetchall(sql + " ORDER BY p.id LIMIT ?", (*params, limit))
        paid = []
        for row in rows:
            if await self._execute_payout(Payout.from_row(row), row["s_id"]):
                paid.append(row["id"])
        return paid

    async def _execute_payout(self, payout: Payout, shift_id: int) -> bool:
        provider = self._provider()
        try:
            if payout.provider_payout_id:
                result = await provider.get_payout(payout.provider_payout_id)
            else:
                dest = await payout_destination(self.db, payout.worker_id)
                if dest is None:
                    await self.db.execute("UPDATE payouts SET payout_error = ? WHERE id = ?",
                                          ("Исполнитель не указал, куда выплачивать: банк для СБП или карту", payout.id))
                    return False
                deposit = await self.deposit_for(shift_id)
                await self.db.execute("UPDATE payouts SET method_id = ? WHERE id = ?", (dest.method_id, payout.id))
                result = await provider.create_payout(
                    amount=payout.net, phone=dest.phone, bank=dest.bank, payout_token=dest.token,
                    deal_id=deposit.provider_deal_id if deposit else None,
                    description=f"НаСмену: оплата смены, выплата №{payout.id}",
                    idempotence_key=f"payout-{payout.id}-{payout.payout_attempts + 1}",
                    metadata={"payout_id": str(payout.id), "booking_id": str(payout.booking_id)},
                )
        except PaymentError as err:
            await self.db.execute("UPDATE payouts SET payout_error = ? WHERE id = ?", (err.message, payout.id))
            return False
        if result.status == SUCCEEDED:
            changed = await self.db.execute_rowcount(
                "UPDATE payouts SET status = 'paid', paid_at = ?, provider_payout_id = ?, payout_error = NULL "
                "WHERE id = ? AND status = 'pending'",
                (self.clock.now().isoformat(), result.id, payout.id))
            return changed == 1
        if result.status == PENDING:
            await self.db.execute("UPDATE payouts SET provider_payout_id = ? WHERE id = ?", (result.id, payout.id))
            return False
        await self.db.execute(
            "UPDATE payouts SET provider_payout_id = NULL, payout_attempts = payout_attempts + 1, payout_error = ? "
            "WHERE id = ?", (result.error or "Выплата отклонена", payout.id))
        return False

    # --- расчёт по смене -------------------------------------------------------------------
    async def settle_finished(self) -> list[Deposit]:
        """Возврат остатка депозита работодателю, когда по смене больше ничего не может измениться:
        смена отменена, либо закрыта и прошёл срок споров, и нет открытых споров."""
        if not self.enabled:
            return []
        deadline = (self.clock.now() - timedelta(hours=self.settings.dispute_window_h)).isoformat()
        rows = await self.db.fetchall(
            """SELECT d.* FROM escrow_deposits d JOIN shifts s ON s.id = d.shift_id
               WHERE d.status = 'succeeded'
                 AND (s.status = 'cancelled' OR (s.status = 'closed' AND s.ends_at <= ?)
                      OR (s.funded = 0 AND s.starts_at <= ?))
                 AND NOT EXISTS (SELECT 1 FROM bookings b WHERE b.shift_id = s.id
                                 AND b.status IN ('booked', 'checked_in', 'checked_out'))
                 AND NOT EXISTS (SELECT 1 FROM disputes x JOIN bookings b ON b.id = x.booking_id
                                 WHERE b.shift_id = s.id AND x.status = 'open')
               ORDER BY d.id LIMIT 20""",
            (deadline, self.clock.now().isoformat()),
        )
        settled = []
        for row in rows:
            deposit = await self._settle(Deposit.from_row(row))
            if deposit is not None:
                settled.append(deposit)
        return settled

    async def _settle(self, deposit: Deposit) -> Deposit | None:
        spent = (await self.db.fetchone(
            """SELECT COALESCE(SUM(p.amount), 0) AS n FROM payouts p JOIN bookings b ON b.id = p.booking_id
               WHERE b.shift_id = ?""", (deposit.shift_id,)))["n"]
        refund = max(deposit.amount - spent, 0)
        terms = self._terms(deposit)
        if terms is None:
            # Единая комиссия: возвращаем её, только если смена не состоялась вовсе.
            fee_charged = deposit.fee if spent else 0
        else:
            # Тарифы: фактическая комиссия по каждому вышедшему исполнителю (новая пара или своя команда),
            # опции — только за состоявшиеся места. Резерв сверх этого возвращается.
            shift = await self.shifts.require(deposit.shift_id)
            fee_charged = min(actual(await self._worked(shift), terms[1], terms[0]).fee, deposit.fee)
        refund += deposit.fee - fee_charged
        refund_id = None
        now = self.clock.now().isoformat()
        if deposit.source == "balance":
            # Оплата была с баланса — остаток возвращается туда же, без запроса к провайдеру.
            changed = await self.db.execute_rowcount(
                "UPDATE escrow_deposits SET status = 'settled', refunded_amount = ?, settled_at = ?, fee_charged = ? "
                "WHERE id = ? AND status = 'succeeded'", (refund, now, fee_charged, deposit.id))
            if changed != 1:
                return None
            if refund > 0:
                await credit_balance(self.db, now, deposit.employer_id, refund, kind="refund",
                                     shift_id=deposit.shift_id, comment=f"Остаток по смене №{deposit.shift_id}")
        else:
            if refund > 0:
                try:
                    refund_id = await self._provider().refund(
                        payment_id=deposit.provider_payment_id, amount=refund, deal_id=deposit.provider_deal_id,
                        description=f"НаСмену: возврат остатка по смене №{deposit.shift_id}",
                        idempotence_key=f"refund-{deposit.id}",
                    )
                except PaymentError:
                    return None
            await self.db.execute(
                "UPDATE escrow_deposits SET status = 'settled', refunded_amount = ?, provider_refund_id = ?, "
                "settled_at = ?, fee_charged = ? WHERE id = ? AND status = 'succeeded'",
                (refund, refund_id, now, fee_charged, deposit.id),
            )
            if self.receipts is not None and deposit.fee > fee_charged:
                # Возвращена часть комиссии — чек возврата прихода на эту сумму.
                await self.receipts.enqueue(
                    source="deposit", ref_id=deposit.id, kind="refund", payment_id=deposit.provider_payment_id,
                    user_id=deposit.employer_id, amount=deposit.fee - fee_charged,
                    description=f"Услуги сервиса НаСмену: подбор исполнителей, смена №{deposit.shift_id}")
        log.info("deposit %s settled: spent %s, refunded %s", deposit.id, spent, refund)
        return await self._deposit(deposit.id)

    async def guaranteed_for_worker(self, worker_id: int) -> int:
        """Сумма по предстоящим и идущим сменам исполнителя, оплата которых уже внесена."""
        row = await self.db.fetchone(
            f"""SELECT COALESCE(SUM(s.pay), 0) AS n FROM bookings b JOIN shifts s ON s.id = b.shift_id
                WHERE b.worker_id = ? AND s.funded = 1 AND b.status IN {tuple(ACTIVE)}
                  AND NOT EXISTS (SELECT 1 FROM disputes x WHERE x.booking_id = b.id AND x.status = 'open')""",
            (worker_id,),
        )
        return row["n"]
