"""Тарифы и цены НаСмену. Чистые расчёты без базы — те же формулы повторяют приложения для предпросмотра.

Модель: высокая комиссия — только за знакомство. Первые NEW_PAIR_SHIFTS смен новой пары
«компания — исполнитель» идут по ставке «новая пара», дальше исполнитель — в «своей команде»
компании и ставка падает. Исполнители, которых компания пригласила сама (код команды), сразу
идут по ставке команды. Все цены — без НДС; НДС (vat_pct) начисляется на услуги сервиса сверху.

На оплате смены резервируется максимум (как будто все места займут новые пары), при расчёте
по смене берётся фактическая комиссия по каждому вышедшему исполнителю, остаток возвращается.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

NEW_PAIR_SHIFTS = 3            # столько смен пары идут по ставке «новая пара»
FREE_HIRE_HOURS = 300          # после стольких часов пары перевод в штат бесплатный
INSTANT_PAYOUT_PCT = 1         # мгновенная выплата исполнителю; «Надёжным» — бесплатно
URGENT_FEE = 199               # «Срочно»: смена наверху ленты и отдельная рассылка, за смену
INSURANCE_FEE = 29             # страховка от несчастного случая, за исполнителя на смене
PERIOD_DAYS = 30               # оплаченный период подписки
AUDIENCES = ("all", "team")    # кому видна смена: всем или только своей команде


@dataclass(frozen=True)
class Tariff:
    code: str
    title: str
    monthly: int            # ₽ в месяц (без НДС); для «Бизнеса» — за точку
    per_point: bool
    max_points: int
    new_pct: int            # комиссия за смену новой пары, % выплаты
    team_pct: int           # комиссия за смену своей команды, % выплаты
    guarantee_pct: int      # гарантия выхода, % выплаты; 0 при guarantee_included
    guarantee_included: bool
    hire_fee: int           # перевод исполнителя в штат, ₽
    audience: str           # для кого тариф

    def price(self, points: int = 1) -> int:
        return self.monthly * (points if self.per_point else 1)


TARIFFS: dict[str, Tariff] = {
    "start": Tariff("start", "Старт", 0, False, 1, 15, 6, 5, False, 15_000, "Разовые смены"),
    "business": Tariff("business", "Бизнес", 4_900, True, 20, 12, 3, 3, False, 10_000, "От ~55 смен в месяц"),
    "network": Tariff("network", "Сеть", 14_900, False, 5, 10, 2, 0, True, 0, "Сети и склады, до 5 точек"),
}
DEFAULT_TARIFF = "start"


def tariff(code: str | None) -> Tariff:
    return TARIFFS.get(code or DEFAULT_TARIFF, TARIFFS[DEFAULT_TARIFF])


def pct(amount: int, percent: float) -> int:
    """Процент от суммы в рублях, округление вверх (как и раньше в безопасной сделке)."""
    return math.ceil(amount * percent / 100) if amount > 0 and percent > 0 else 0


@dataclass(frozen=True)
class Rates:
    """Ставки, зафиксированные в момент оплаты смены: смена тарифа потом не меняет цену смены."""
    tariff: str
    new_pct: float
    team_pct: float
    guarantee_pct: float
    vat_pct: float
    urgent_fee: int = URGENT_FEE
    insurance_fee: int = INSURANCE_FEE

    def to_json(self) -> dict:
        return dict(self.__dict__)

    @classmethod
    def from_json(cls, data: dict | None, fallback: "Rates") -> "Rates":
        if not data:
            return fallback
        return cls(**{k: data.get(k, getattr(fallback, k)) for k in fallback.__dict__})


def rates_for(t: Tariff, vat_pct: float) -> Rates:
    return Rates(t.code, t.new_pct, t.team_pct, t.guarantee_pct if not t.guarantee_included else 0, vat_pct)


def flat_rates(fee_pct: float) -> Rates:
    """Старый режим PRICING=flat: одна комиссия на всё, без НДС сверху и платных опций."""
    return Rates("flat", fee_pct, fee_pct, 0, 0, 0, 0)


@dataclass(frozen=True)
class Options:
    guarantee: bool = False
    urgent: bool = False
    insurance: bool = False
    audience: str = "all"


@dataclass(frozen=True)
class Breakdown:
    """Расшифровка цены смены. amount — выплаты исполнителям, fee — всё, что берёт сервис (с НДС)."""
    amount: int
    commission: int
    commission_pct: float
    guarantee: int
    urgent: int
    insurance: int
    vat: int
    team_only: bool

    @property
    def net(self) -> int:
        return self.commission + self.guarantee + self.urgent + self.insurance

    @property
    def fee(self) -> int:
        return self.net + self.vat

    @property
    def total(self) -> int:
        return self.amount + self.fee


def quote(pay: int, slots: int, options: Options, rates: Rates) -> Breakdown:
    """Сколько заплатить при оплате смены: комиссия — по максимальной ставке смены."""
    amount = pay * slots
    team_only = options.audience == "team"
    commission_pct = rates.team_pct if team_only else rates.new_pct
    commission = pct(amount, commission_pct)
    guarantee = pct(amount, rates.guarantee_pct) if options.guarantee else 0
    urgent = rates.urgent_fee if options.urgent else 0
    insurance = rates.insurance_fee * slots if options.insurance else 0
    net = commission + guarantee + urgent + insurance
    return Breakdown(amount, commission, commission_pct, guarantee, urgent, insurance, pct(net, rates.vat_pct),
                     team_only)


@dataclass(frozen=True)
class Worked:
    """Одна состоявшаяся запись при расчёте по смене."""
    amount: int        # фактически начислено исполнителю
    team: bool         # своя команда компании (или 4-я+ смена пары)


def actual(worked: list[Worked], options: Options, rates: Rates) -> Breakdown:
    """Фактическая цена по итогам смены. Не вышел никто — сервис не берёт ничего."""
    amount = sum(w.amount for w in worked if w.amount > 0)
    paid = [w for w in worked if w.amount > 0]
    commission = sum(pct(w.amount, rates.team_pct if w.team else rates.new_pct) for w in paid)
    guarantee = sum(pct(w.amount, rates.guarantee_pct) for w in paid) if options.guarantee else 0
    urgent = rates.urgent_fee if options.urgent and paid else 0
    insurance = rates.insurance_fee * len(paid) if options.insurance else 0
    net = commission + guarantee + urgent + insurance
    effective = round(100 * commission / amount, 2) if amount else 0
    return Breakdown(amount, commission, effective, guarantee, urgent, insurance, pct(net, rates.vat_pct),
                     options.audience == "team")


def instant_fee(amount: int, reliable: bool) -> int:
    return 0 if reliable else pct(amount, INSTANT_PAYOUT_PCT)


def hire_fee(t: Tariff, pair_hours: float) -> int:
    return 0 if pair_hours >= FREE_HIRE_HOURS else t.hire_fee


def switch_charge(current: Tariff, current_points: int, remaining_days: float, new: Tariff, new_points: int) -> int:
    """Доплата при смене платного тарифа: новый месяц минус неиспользованный остаток текущего."""
    credit = math.floor(current.price(current_points) * max(0.0, min(remaining_days, PERIOD_DAYS)) / PERIOD_DAYS)
    return max(new.price(new_points) - credit, 0)


def with_vat(amount: int, vat_pct: float) -> int:
    return amount + pct(amount, vat_pct)


def catalog(vat_pct: float) -> dict:
    """Тарифы и платные опции для приложений, лендинга и бота."""
    return {
        "vat_pct": vat_pct,
        "new_pair_shifts": NEW_PAIR_SHIFTS,
        "free_hire_hours": FREE_HIRE_HOURS,
        "period_days": PERIOD_DAYS,
        "tariffs": [{
            "code": t.code, "title": t.title, "monthly": t.monthly, "per_point": t.per_point,
            "max_points": t.max_points, "new_pct": t.new_pct, "team_pct": t.team_pct,
            "guarantee_pct": t.guarantee_pct, "guarantee_included": t.guarantee_included,
            "hire_fee": t.hire_fee, "audience": t.audience,
        } for t in TARIFFS.values()],
        "extras": {"instant_payout_pct": INSTANT_PAYOUT_PCT, "urgent_fee": URGENT_FEE,
                   "insurance_fee": INSURANCE_FEE},
    }
