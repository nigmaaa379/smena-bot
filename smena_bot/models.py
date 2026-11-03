from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _optional(row: Mapping[str, Any], **defaults: Any) -> dict[str, Any]:
    """Колонки поздних миграций: в старых выборках их может не быть."""
    keys = row.keys()
    result = {}
    for name, default in defaults.items():
        if name not in keys:
            result[name] = default
        elif isinstance(default, bool):
            result[name] = bool(row[name])
        elif name.endswith("_at") or name.endswith("_until"):
            result[name] = _dt(row[name])
        else:
            result[name] = row[name] if row[name] is not None or default is None else default
    return result


@dataclass(frozen=True)
class User:
    id: int
    role: str
    full_name: str
    phone: str
    region: str
    city: str
    inn: str
    birth_date: str | None
    company_name: str | None
    verified: bool
    blocked: bool
    strikes: int
    notify_new: bool
    rating_sum: int
    rating_count: int
    payout_bank: str | None = None
    tax_status: str = "pending"
    tax_form: str | None = None
    tax_ogrnip: str | None = None
    tax_checked_at: datetime | None = None
    tariff: str = "start"              # тариф компании: start | business | network
    tariff_points: int = 1             # точек на тарифе «Бизнес»
    tariff_until: datetime | None = None
    tariff_next: str | None = None     # тариф с конца оплаченного периода
    team_code: str | None = None       # код приглашения в свою команду
    instant_payouts: bool = False      # исполнитель: все выплаты — мгновенно (1%, «Надёжным» бесплатно)
    autopay_method_id: int | None = None   # компания: карта для автопродления тарифа (None — выключено)

    @property
    def can_book(self) -> bool:
        """Брать смены могут только подтверждённые самозанятые или ИП."""
        return self.is_worker and self.tax_status == "confirmed"

    @property
    def is_worker(self) -> bool:
        return self.role == "worker"

    @property
    def is_employer(self) -> bool:
        return self.role == "employer"

    @property
    def rating(self) -> float | None:
        return round(self.rating_sum / self.rating_count, 2) if self.rating_count else None

    @property
    def display_name(self) -> str:
        return self.company_name or self.full_name

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "User":
        return cls(
            id=row["id"], role=row["role"], full_name=row["full_name"], phone=row["phone"],
            region=row["region"], city=row["city"], inn=row["inn"], birth_date=row["birth_date"],
            company_name=row["company_name"], verified=bool(row["verified"]),
            blocked=bool(row["blocked"]), strikes=row["strikes"], notify_new=bool(row["notify_new"]),
            rating_sum=row["rating_sum"], rating_count=row["rating_count"],
            payout_bank=row["payout_bank"], tax_status=row["tax_status"], tax_form=row["tax_form"],
            tax_ogrnip=row["tax_ogrnip"],
            tax_checked_at=_dt(row["tax_checked_at"]),
            **_optional(row, tariff="start", tariff_points=1, tariff_until=None, tariff_next=None,
                        team_code=None, instant_payouts=False, autopay_method_id=None),
        )


@dataclass(frozen=True)
class Shift:
    id: int
    employer_id: int
    title: str
    category: str
    region: str
    city: str
    address: str
    lat: float
    lon: float
    starts_at: datetime
    ends_at: datetime
    pay: int
    slots: int
    description: str
    status: str
    checkin_code: str = ""
    funded: bool = False  # фонд оплаты внесён работодателем (безопасная сделка)
    booked: int = 0  # количество активных записей (заполняется запросом)
    audience: str = "all"      # all — всем, team — только своей команде
    guarantee: bool = False    # гарантия выхода: замена при поздней отмене или невыходе
    urgent: bool = False       # «Срочно»: наверху ленты, рассылка всем сразу
    insurance: bool = False    # страховка от несчастного случая для каждого исполнителя
    published_at: datetime | None = None

    @property
    def free_slots(self) -> int:
        return max(self.slots - self.booked, 0)

    @property
    def hours(self) -> float:
        return round((self.ends_at - self.starts_at).total_seconds() / 3600, 1)

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "Shift":
        keys = row.keys()
        return cls(
            id=row["id"], employer_id=row["employer_id"], title=row["title"],
            category=row["category"], region=row["region"], city=row["city"],
            address=row["address"], lat=row["lat"], lon=row["lon"],
            starts_at=_dt(row["starts_at"]), ends_at=_dt(row["ends_at"]), pay=row["pay"],
            slots=row["slots"], description=row["description"], status=row["status"],
            checkin_code=row["checkin_code"] if "checkin_code" in keys else "",
            funded=bool(row["funded"]) if "funded" in keys else False,
            booked=row["booked"] if "booked" in keys else 0,
            **_optional(row, audience="all", guarantee=False, urgent=False, insurance=False, published_at=None),
        )


@dataclass(frozen=True)
class Booking:
    id: int
    shift_id: int
    worker_id: int
    status: str
    created_at: datetime
    cancelled_at: datetime | None
    checkin_at: datetime | None
    checkout_at: datetime | None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "Booking":
        return cls(
            id=row["id"], shift_id=row["shift_id"], worker_id=row["worker_id"],
            status=row["status"], created_at=_dt(row["created_at"]),
            cancelled_at=_dt(row["cancelled_at"]), checkin_at=_dt(row["checkin_at"]),
            checkout_at=_dt(row["checkout_at"]),
        )


@dataclass(frozen=True)
class Payout:
    id: int
    booking_id: int
    worker_id: int
    amount: int
    status: str
    created_at: datetime
    paid_at: datetime | None
    paid_by: int | None = None
    provider_payout_id: str | None = None
    payout_attempts: int = 0
    payout_error: str | None = None
    method_id: int | None = None
    instant: bool = False          # мгновенная выплата
    instant_fee: int = 0           # удержано за мгновенную выплату, ₽
    available_at: datetime | None = None  # обычная выплата уходит не раньше

    @property
    def net(self) -> int:
        """Сколько придёт исполнителю."""
        return self.amount - self.instant_fee

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "Payout":
        keys = row.keys()
        return cls(
            id=row["id"], booking_id=row["booking_id"], worker_id=row["worker_id"],
            amount=row["amount"], status=row["status"], created_at=_dt(row["created_at"]),
            paid_at=_dt(row["paid_at"]), paid_by=row["paid_by"],
            provider_payout_id=row["provider_payout_id"] if "provider_payout_id" in keys else None,
            payout_attempts=row["payout_attempts"] if "payout_attempts" in keys else 0,
            payout_error=row["payout_error"] if "payout_error" in keys else None,
            method_id=row["method_id"] if "method_id" in keys else None,
            **_optional(row, instant=False, instant_fee=0, available_at=None),
        )


@dataclass(frozen=True)
class Deposit:
    """Оплата смены работодателем, которую держит платёжный партнёр до расчёта."""

    id: int
    shift_id: int
    employer_id: int
    amount: int
    fee: int
    status: str
    provider: str
    provider_payment_id: str | None
    provider_deal_id: str | None
    confirmation_url: str | None
    refunded_amount: int
    created_at: datetime
    paid_at: datetime | None
    settled_at: datetime | None
    source: str = "checkout"          # checkout — страница оплаты, card — сохранённая карта, balance — баланс
    method_id: int | None = None
    rates: str | None = None          # JSON ставок на момент оплаты (services/pricing.Rates)
    fee_charged: int | None = None    # фактическая выручка сервиса после расчёта по смене

    @property
    def total(self) -> int:
        return self.amount + self.fee

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "Deposit":
        return cls(
            id=row["id"], shift_id=row["shift_id"], employer_id=row["employer_id"], amount=row["amount"],
            fee=row["fee"], status=row["status"], provider=row["provider"],
            provider_payment_id=row["provider_payment_id"], provider_deal_id=row["provider_deal_id"],
            confirmation_url=row["confirmation_url"], refunded_amount=row["refunded_amount"],
            created_at=_dt(row["created_at"]), paid_at=_dt(row["paid_at"]), settled_at=_dt(row["settled_at"]),
            source=row["source"] if "source" in row.keys() else "checkout",
            method_id=row["method_id"] if "method_id" in row.keys() else None,
            **_optional(row, rates=None, fee_charged=None),
        )


@dataclass(frozen=True)
class Dispute:
    id: int
    booking_id: int
    opened_by: int
    opened_role: str
    reason: str
    comment: str
    status: str
    resolution: str | None
    worker_amount: int | None
    resolution_comment: str | None
    resolved_by: int | None
    created_at: datetime
    resolved_at: datetime | None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "Dispute":
        return cls(
            id=row["id"], booking_id=row["booking_id"], opened_by=row["opened_by"],
            opened_role=row["opened_role"], reason=row["reason"], comment=row["comment"],
            status=row["status"], resolution=row["resolution"], worker_amount=row["worker_amount"],
            resolution_comment=row["resolution_comment"], resolved_by=row["resolved_by"],
            created_at=_dt(row["created_at"]), resolved_at=_dt(row["resolved_at"]),
        )


@dataclass(frozen=True)
class Company:
    """Реквизиты компании-заказчика: попадают в договоры и акты."""

    user_id: int
    legal_form: str          # ooo | ip
    inn: str
    kpp: str
    ogrn: str
    full_name: str
    short_name: str
    legal_address: str
    registry_status: str
    source: str              # registry — данные из ЕГРЮЛ/ЕГРИП, manual — введены вручную
    signatory_name: str
    signatory_position: str
    signatory_basis: str     # charter | power_of_attorney | egrip
    signatory_doc: str
    bik: str
    bank_name: str
    account: str
    corr_account: str
    doc_email: str
    checked_at: datetime | None
    updated_at: datetime

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "Company":
        return cls(
            user_id=row["user_id"], legal_form=row["legal_form"], inn=row["inn"], kpp=row["kpp"],
            ogrn=row["ogrn"], full_name=row["full_name"], short_name=row["short_name"],
            legal_address=row["legal_address"], registry_status=row["registry_status"], source=row["source"],
            signatory_name=row["signatory_name"], signatory_position=row["signatory_position"],
            signatory_basis=row["signatory_basis"], signatory_doc=row["signatory_doc"], bik=row["bik"],
            bank_name=row["bank_name"], account=row["account"], corr_account=row["corr_account"],
            doc_email=row["doc_email"], checked_at=_dt(row["checked_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )
