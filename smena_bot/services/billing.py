"""Подписка компании на тариф: подключение, смена с пересчётом, продление и переход на «Старт».

Платные тарифы оплачиваются с баланса компании (пополнение по счёту) на PERIOD_DAYS дней вперёд,
цены тарифов — без НДС, к списанию добавляется НДС. Повышение и смена точек — сразу, с зачётом
неиспользованного остатка текущего периода. Переход на «Старт» — с конца оплаченного периода.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from ..clock import Clock
from ..config import Settings
from ..db import Database
from ..models import User
from . import pricing
from .errors import ConflictError, DomainError, PermissionDeniedError
from .users import UserService
from .wallet import balance_of, debit_balance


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
    event: str          # renewed | downgraded | expired (не хватило денег)
    charged: int = 0


class BillingService:
    def __init__(self, db: Database, clock: Clock, settings: Settings, users: UserService) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings
        self.users = users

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
            if user.blocked or not await debit_balance(
                    self.db, now.isoformat(), user.id, charge, kind="subscription",
                    comment=f"Продление тарифа «{current.title}», 30 дней"):
                await self._set(user.id, pricing.DEFAULT_TARIFF, 1, None)
                events.append(RenewalEvent(await self.users.require(user.id), "expired"))
                continue
            await self._set(user.id, current.code, user.tariff_points,
                            user.tariff_until + timedelta(days=pricing.PERIOD_DAYS))
            events.append(RenewalEvent(await self.users.require(user.id), "renewed", charge))
        return events
