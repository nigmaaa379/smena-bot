"""Подписка компании на тариф: подключение, смена с пересчётом, продление и переход на «Старт».

Платные тарифы оплачиваются с баланса компании (пополнение по счёту) на PERIOD_DAYS дней вперёд,
цены тарифов — без НДС, к списанию добавляется НДС. Повышение и смена точек — сразу, с зачётом
неиспользованного остатка текущего периода. Переход на «Старт» — с конца оплаченного периода.

Автопродление с карты: компания явно включает его и выбирает привязанную карту (payment_methods).
В конце периода сначала списываем с баланса; если не хватает — автоплатёж ЮKassa по сохранённой карте
(без участия пользователя, payment_method_id). Сбой платёжного сервиса — повторяем в течение
AUTOPAY_GRACE, тариф пока сохраняется; отказ банка — переход на «Старт». Удалили карту — автопродление выключено.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from ..clock import Clock
from ..config import Settings
from ..db import Database
from ..models import User
from . import pricing
from .errors import ConflictError, DomainError, NotFoundError, PermissionDeniedError
from .payments import CANCELLED, SUCCEEDED, PaymentError, PaymentProvider
from .users import UserService
from .wallet import Method, balance_of, debit_balance, payment_card

AUTOPAY_GRACE = timedelta(hours=24)    # столько повторяем автоплатёж при сбое платёжного сервиса


@dataclass(frozen=True)
class Subscription:
    tariff: pricing.Tariff
    points: int
    until: datetime | None
    next: pricing.Tariff | None
    vat_pct: float

    @property
    def price(self) -> int:
        """Ежемесячный платёж, ₽ без НДС."""
        return self.tariff.price(self.points)

    @property
    def price_with_vat(self) -> int:
        return pricing.with_vat(self.price, self.vat_pct)


@dataclass(frozen=True)
class RenewalEvent:
    user: User
    event: str          # renewed | downgraded | expired (не хватило денег) | autopay_failed (карта отклонена)
    charged: int = 0
    via: str = "balance"     # balance | card
    card: str = ""           # «Visa •• 4242» — для текста уведомления


@dataclass(frozen=True)
class Autopay:
    available: bool          # тарифы и оплата картой подключены
    enabled: bool
    card: Method | None


class BillingService:
    def __init__(self, db: Database, clock: Clock, settings: Settings, users: UserService,
                 provider: PaymentProvider | None = None) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings
        self.users = users
        self.provider = provider
        self.receipts = None  # ReceiptService — чек на автоплатёж, назначается в Services.build

    # --- автопродление с карты ------------------------------------------------------------------
    @property
    def autopay_available(self) -> bool:
        return self.settings.tariffs_enabled and self.settings.escrow_enabled and self.provider is not None

    async def _autopay_card(self, user: User) -> Method | None:
        if not user.autopay_method_id:
            return None
        try:
            return await payment_card(self.db, user.id, user.autopay_method_id)
        except NotFoundError:
            return None

    async def autopay(self, user: User) -> Autopay:
        card = await self._autopay_card(user)
        return Autopay(self.autopay_available, card is not None and self.autopay_available, card)

    async def set_autopay(self, employer_id: int, enabled: bool, method_id: int | None = None) -> Autopay:
        """Включить автопродление с выбранной карты (по умолчанию — основной) или выключить."""
        employer = await self._employer(employer_id)
        if not enabled:
            await self.db.execute("UPDATE users SET autopay_method_id = NULL WHERE id = ?", (employer_id,))
            return await self.autopay(await self.users.require(employer_id))
        if not self.autopay_available:
            raise DomainError("Автопродление с карты пока не подключено.")
        if method_id is None:
            row = await self.db.fetchone(
                "SELECT id FROM payment_methods WHERE user_id = ? AND purpose = 'payment' AND type = 'card' "
                "AND status = 'active' ORDER BY is_default DESC, id DESC LIMIT 1", (employer_id,))
            if row is None:
                raise ConflictError("Сначала привяжите карту компании в кошельке.")
            method_id = row["id"]
        card = await payment_card(self.db, employer.id, method_id)
        if card.type != "card":
            raise DomainError("Для автопродления нужна банковская карта.")
        await self.db.execute("UPDATE users SET autopay_method_id = ? WHERE id = ?", (card.id, employer_id))
        return await self.autopay(await self.users.require(employer_id))

    async def _charge_card(self, user: User, card: Method, tariff: pricing.Tariff, amount: int) -> str:
        """Автоплатёж за следующий период: succeeded | pending (повторим позже) | failed."""
        now = self.clock.now()
        period = user.tariff_until.isoformat()
        row = await self.db.fetchone("SELECT * FROM subscription_charges WHERE user_id = ? AND period_from = ?",
                                     (user.id, period))
        if row is None:
            charge_id = await self.db.execute(
                """INSERT INTO subscription_charges (user_id, method_id, tariff, points, amount, period_from,
                       created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (user.id, card.id, tariff.code, max(user.tariff_points, 1), amount, period, now.isoformat(),
                 now.isoformat()))
            row = await self.db.fetchone("SELECT * FROM subscription_charges WHERE id = ?", (charge_id,))
        if row["status"] != "pending":
            return row["status"]
        try:
            if row["payment_id"]:
                result = await self.provider.get_payment(row["payment_id"])
            else:
                result = await self.provider.charge_saved_card(
                    amount=amount, payment_method_id=card.token, idempotence_key=f"sub-{user.id}-{row['id']}",
                    description=f"НаСмену: тариф «{tariff.title}», {pricing.PERIOD_DAYS} дней",
                    metadata={"kind": "subscription", "user_id": str(user.id), "charge_id": str(row["id"])})
        except PaymentError as err:
            if now - user.tariff_until < AUTOPAY_GRACE:
                await self._update_charge(row["id"], "pending", error=err.message)
                return "pending"
            await self._update_charge(row["id"], "failed", error=err.message)
            return "failed"
        status = ("succeeded" if result.status == SUCCEEDED else "failed" if result.status == CANCELLED
                  or now - user.tariff_until >= AUTOPAY_GRACE else "pending")
        await self._update_charge(row["id"], status, payment_id=result.id)
        if status == "succeeded" and self.receipts is not None:
            await self.receipts.enqueue(
                source="subscription", ref_id=row["id"], kind="payment", payment_id=result.id, user_id=user.id,
                amount=amount, description=f"Доступ к сервису НаСмену, тариф «{tariff.title}», "
                                           f"{pricing.PERIOD_DAYS} дней")
        return status

    async def _update_charge(self, charge_id: int, status: str, *, payment_id: str | None = None,
                             error: str | None = None) -> None:
        await self.db.execute(
            "UPDATE subscription_charges SET status = ?, payment_id = COALESCE(?, payment_id), error = ?, "
            "updated_at = ? WHERE id = ?", (status, payment_id, error, self.clock.now().isoformat(), charge_id))

    def subscription(self, user: User) -> Subscription:
        current = pricing.tariff(user.tariff)
        nxt = pricing.TARIFFS.get(user.tariff_next) if user.tariff_next else None
        return Subscription(current, max(user.tariff_points, 1), user.tariff_until, nxt, self.settings.vat_pct)

    def rates(self, employer: User | None) -> pricing.Rates:
        if not self.settings.tariffs_enabled:
            return pricing.flat_rates(self.settings.escrow_fee_pct)
        return pricing.rates_for(pricing.tariff(employer.tariff if employer else None), self.settings.vat_pct)

    async def preview(self, employer_id: int, code: str, points: int = 1) -> int:
        """Сколько спишется с баланса при переходе (с НДС). 0 — переход на «Старт» или без доплаты."""
        employer = await self._employer(employer_id)
        new, points = self._validate(code, points)
        return self._charge(employer, new, points)

    def _validate(self, code: str, points: int) -> tuple[pricing.Tariff, int]:
        if not self.settings.tariffs_enabled:
            raise DomainError("Тарифы не подключены: сервис работает с единой комиссией.")
        if code not in pricing.TARIFFS:
            raise DomainError("Неизвестный тариф.")
        new = pricing.TARIFFS[code]
        points = int(points or 1)
        if not 1 <= points <= new.max_points:
            raise DomainError(f"На тарифе «{new.title}» — от 1 до {new.max_points} точек.")
        return new, points

    def _remaining_days(self, employer: User) -> float:
        if employer.tariff_until is None:
            return 0.0
        return max((employer.tariff_until - self.clock.now()).total_seconds() / 86400, 0.0)

    def _charge(self, employer: User, new: pricing.Tariff, points: int) -> int:
        if new.monthly == 0:
            return 0
        current = pricing.tariff(employer.tariff)
        net = pricing.switch_charge(current, max(employer.tariff_points, 1), self._remaining_days(employer),
                                    new, points) if current.monthly else new.price(points)
        return pricing.with_vat(net, self.settings.vat_pct)

    async def _employer(self, employer_id: int) -> User:
        employer = await self.users.require(employer_id)
        if not employer.is_employer:
            raise PermissionDeniedError("Тарифы — для компаний.")
        if employer.blocked:
            raise PermissionDeniedError("Аккаунт компании заблокирован.")
        return employer

    async def change(self, employer_id: int, code: str, points: int = 1) -> tuple[Subscription, int]:
        """Перейти на тариф. Возвращает подписку и списанную сумму (₽ с НДС)."""
        employer = await self._employer(employer_id)
        new, points = self._validate(code, points)
        current = pricing.tariff(employer.tariff)
        now = self.clock.now()
        if new.code == current.code and points == employer.tariff_points:
            if employer.tariff_next:
                # Передумали уходить на «Старт» — оставляем текущий тариф.
                await self.db.execute("UPDATE users SET tariff_next = NULL WHERE id = ?", (employer_id,))
                return self.subscription(await self.users.require(employer_id)), 0
            raise ConflictError(f"Тариф «{new.title}» уже подключён.")
        if new.monthly == 0:
            if current.monthly and employer.tariff_until and employer.tariff_until > now:
                await self.db.execute("UPDATE users SET tariff_next = ? WHERE id = ?", (new.code, employer_id))
            else:
                await self._set(employer_id, new.code, 1, None)
            return self.subscription(await self.users.require(employer_id)), 0
        charge = self._charge(employer, new, points)
        stamp = now.isoformat()
        if charge and not await debit_balance(
                self.db, stamp, employer_id, charge, kind="subscription",
                comment=f"Тариф «{new.title}»" + (f", точек: {points}" if new.per_point else "") + ", 30 дней"):
            available = await balance_of(self.db, employer_id)
            raise ConflictError(f"Для тарифа «{new.title}» нужно {charge} ₽ с НДС, на балансе {available} ₽. "
                                "Пополните баланс по счёту в кошельке.")
        await self._set(employer_id, new.code, points, now + timedelta(days=pricing.PERIOD_DAYS))
        return self.subscription(await self.users.require(employer_id)), charge

    async def _set(self, user_id: int, code: str, points: int, until: datetime | None) -> None:
        await self.db.execute(
            "UPDATE users SET tariff = ?, tariff_points = ?, tariff_until = ?, tariff_next = NULL WHERE id = ?",
            (code, points, until.isoformat() if until else None, user_id))

    async def renew_due(self) -> list[RenewalEvent]:
        """Фоновая задача: конец оплаченного периода — продлеваем с баланса или переводим на «Старт»."""
        if not self.settings.tariffs_enabled:
            return []
        now = self.clock.now()
        rows = await self.db.fetchall(
            "SELECT * FROM users WHERE tariff != 'start' AND tariff_until IS NOT NULL AND tariff_until <= ? "
            "ORDER BY id LIMIT 50", (now.isoformat(),))
        events = []
        for row in rows:
            user = User.from_row(row)
            current = pricing.tariff(user.tariff)
            if user.tariff_next and pricing.tariff(user.tariff_next).monthly == 0:
                await self._set(user.id, user.tariff_next, 1, None)
                events.append(RenewalEvent(await self.users.require(user.id), "downgraded"))
                continue
            charge = pricing.with_vat(current.price(max(user.tariff_points, 1)), self.settings.vat_pct)
            card = await self._autopay_card(user) if self.autopay_available else None
            via, outcome = "balance", "failed"
            if user.blocked:
                outcome = "failed"
            elif await debit_balance(self.db, now.isoformat(), user.id, charge, kind="subscription",
                                     comment=f"Продление тарифа «{current.title}», 30 дней"):
                outcome = "succeeded"
            elif card is not None:
                via, outcome = "card", await self._charge_card(user, card, current, charge)
            if outcome == "pending":
                continue          # платёжный сервис не ответил — тариф сохраняется, повторим в следующий раз
            if outcome != "succeeded":
                await self._set(user.id, pricing.DEFAULT_TARIFF, 1, None)
                events.append(RenewalEvent(await self.users.require(user.id),
                                           "autopay_failed" if via == "card" else "expired", via=via,
                                           card=card.title if via == "card" and card else ""))
                continue
            await self._set(user.id, current.code, user.tariff_points,
                            user.tariff_until + timedelta(days=pricing.PERIOD_DAYS))
            events.append(RenewalEvent(await self.users.require(user.id), "renewed", charge, via=via,
                                       card=card.title if via == "card" and card else ""))
        return events
