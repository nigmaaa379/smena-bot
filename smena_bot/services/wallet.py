"""Кошелёк: способы оплаты работодателя, способы выплат исполнителя, баланс компании и история.

* Работодатель привязывает карту — её данные вводятся на странице платёжного партнёра, у нас
  остаётся только id сохранённого способа оплаты (токен) и маска «•• 4242». Смену можно оплатить
  этой картой без повторного ввода или с баланса компании.
* Баланс пополняется банковским переводом по счёту. Деньги поступают на номинальный счёт
  платёжного партнёра (реквизиты — в настройках INVOICE_RECIPIENT_*); зачисление подтверждает
  администратор по выписке. Оплата смены с баланса резервирует сумму сразу.
* Исполнитель выбирает, куда получать деньги: СБП (телефон + банк) или карта. Карту он вводит
  в виджете платёжного партнёра, нам приходит только payout_token и последние цифры.
* История операций собирается из оплат смен, возвратов, пополнений и выплат — отдельного
  «зеркала» денег у нас нет, баланс ведётся в таблице balances с журналом balance_entries.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Mapping

from ..clock import Clock
from ..config import Settings
from ..db import Database
from ..models import User
from .errors import ConflictError, DomainError, NotFoundError, PermissionDeniedError
from .payments import CANCELLED, SBP_BANKS, SUCCEEDED, CardBinding, PaymentError, PaymentProvider
from .validation import clean_bank_name, normalize_phone

if TYPE_CHECKING:  # pragma: no cover
    from .companies import CompanyService
    from .escrow import EscrowService
    from .payouts import PayoutService

PAYMENT, PAYOUT = "payment", "payout"
CARD, SBP = "card", "sbp"
MAX_METHODS = 5
MAX_AWAITING_TOPUPS = 5
MAX_PENDING = 3                # незавершённых привязок карты одновременно
TOPUP_MAX = 10_000_000
PAYOUT_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:=+/\-]{8,512}$")
CARD_TYPE_RE = re.compile(r"^[A-Za-z ]{0,20}$")


class WalletUnavailable(DomainError):
    code = "method_unavailable"


def _dt(raw: str | None) -> datetime | None:
    return datetime.fromisoformat(raw) if raw else None


def mask_phone(phone: str | None) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) != 11:
        return ""
    return f"+7 {digits[1:4]} ***-**-{digits[-2:]}"


def sbp_title(bank: str, phone: str) -> str:
    return f"СБП · {bank} · {mask_phone(phone)}"


def card_title(card_type: str, last4: str) -> str:
    return f"{card_type or 'Карта'} •• {last4}"


def _hash(nonce: str) -> str:
    return hashlib.sha256(nonce.encode()).hexdigest()


@dataclass(frozen=True)
class Method:
    id: int
    user_id: int
    purpose: str            # payment — оплата смен (работодатель), payout — выплаты (исполнитель)
    type: str               # card | sbp
    status: str             # pending | active | removed
    provider: str
    token: str | None       # id сохранённой карты или payout_token; наружу не отдаётся никогда
    title: str
    card_last4: str | None
    card_type: str | None
    bank: str | None
    phone: str | None
    is_default: bool
    provider_ref: str | None
    confirmation_url: str | None
    created_at: datetime

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "Method":
        return cls(
            id=row["id"], user_id=row["user_id"], purpose=row["purpose"], type=row["type"], status=row["status"],
            provider=row["provider"], token=row["token"], title=row["title"], card_last4=row["card_last4"],
            card_type=row["card_type"], bank=row["bank"], phone=row["phone"], is_default=bool(row["is_default"]),
            provider_ref=row["provider_ref"], confirmation_url=row["confirmation_url"],
            created_at=_dt(row["created_at"]),
        )


@dataclass(frozen=True)
class Topup:
    id: int
    user_id: int
    amount: int
    status: str             # awaiting | paid | cancelled
    number: str
    created_at: datetime
    paid_at: datetime | None
    bank_ref: str | None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "Topup":
        return cls(id=row["id"], user_id=row["user_id"], amount=row["amount"], status=row["status"],
                   number=row["number"], created_at=_dt(row["created_at"]), paid_at=_dt(row["paid_at"]),
                   bank_ref=row["bank_ref"])


@dataclass(frozen=True)
class Destination:
    """Куда отправить выплату исполнителю."""

    method_id: int | None
    phone: str
    bank: str
    token: str | None
    title: str


@dataclass(frozen=True)
class Transaction:
    key: str                # уникален в пределах истории пользователя: payout-12, shift-5, refund-5, topup-3
    kind: str               # payout | shift_payment | refund | topup | subscription | hire
    title: str
    amount: int             # со знаком: + пришло, − ушло
    status: str             # pending | held | done | failed | cancelled
    at: datetime
    shift_id: int | None = None
    method_title: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class EmployerWallet:
    available: int
    reserved: int
    awaiting: int
    methods: list[Method]
    topups: list[Topup]
    transactions: list[Transaction]


@dataclass(frozen=True)
class WorkerWallet:
    guaranteed: int
    pending: int
    paid: int
    month: int
    completed: int
    failed: int
    methods: list[Method]
    transactions: list[Transaction]


# --- общие операции (используются и безопасной сделкой) ------------------------------------

async def payout_destination(db: Database, worker_id: int) -> Destination | None:
    row = await db.fetchone(
        "SELECT * FROM payment_methods WHERE user_id = ? AND purpose = 'payout' AND status = 'active' "
        "ORDER BY is_default DESC, id DESC LIMIT 1", (worker_id,))
    if row is not None:
        m = Method.from_row(row)
        return Destination(m.id, m.phone or "", m.bank or "", m.token if m.type == CARD else None, m.title)
    legacy = await db.fetchone("SELECT phone, payout_bank FROM users WHERE id = ?", (worker_id,))
    if legacy and legacy["payout_bank"] and legacy["phone"]:
        return Destination(None, legacy["phone"], legacy["payout_bank"], None,
                           sbp_title(legacy["payout_bank"], legacy["phone"]))
    return None


async def upsert_sbp(db: Database, now: str, user_id: int, phone: str, bank: str) -> int:
    """СБП на номер телефона: обновить банк у существующей записи с этим номером или добавить новую.
    Новая или изменённая запись становится основной."""
    row = await db.fetchone(
        "SELECT id FROM payment_methods WHERE user_id = ? AND purpose = 'payout' AND type = 'sbp' "
        "AND status = 'active' AND phone = ?", (user_id, phone))
    if row is not None:
        method_id = row["id"]
        await db.execute("UPDATE payment_methods SET bank = ?, title = ?, updated_at = ? WHERE id = ?",
                         (bank, sbp_title(bank, phone), now, method_id))
    else:
        method_id = await db.execute(
            """INSERT INTO payment_methods (user_id, purpose, type, status, provider, title, bank, phone,
                   created_at, updated_at) VALUES (?, 'payout', 'sbp', 'active', 'sbp', ?, ?, ?, ?, ?)""",
            (user_id, sbp_title(bank, phone), bank, phone, now, now))
    await _make_default(db, user_id, PAYOUT, method_id)
    return method_id


async def _make_default(db: Database, user_id: int, purpose: str, method_id: int) -> None:
    await db.execute(
        "UPDATE payment_methods SET is_default = CASE WHEN id = ? THEN 1 ELSE 0 END "
        "WHERE user_id = ? AND purpose = ? AND status = 'active'", (method_id, user_id, purpose))


async def balance_of(db: Database, user_id: int) -> int:
    row = await db.fetchone("SELECT available FROM balances WHERE user_id = ?", (user_id,))
    return row["available"] if row else 0


async def debit_balance(db: Database, now: str, user_id: int, amount: int, *, kind: str,
                        shift_id: int | None = None, comment: str = "") -> bool:
    """Списание с баланса одним условным UPDATE: два одновременных списания не уведут баланс в минус."""
    changed = await db.execute_rowcount(
        "UPDATE balances SET available = available - ?, updated_at = ? WHERE user_id = ? AND available >= ?",
        (amount, now, user_id, amount))
    if changed != 1:
        return False
    await db.execute(
        "INSERT INTO balance_entries (user_id, amount, kind, shift_id, comment, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, -amount, kind, shift_id, comment, now))
    return True


async def credit_balance(db: Database, now: str, user_id: int, amount: int, *, kind: str,
                         shift_id: int | None = None, topup_id: int | None = None, comment: str = "") -> None:
    await db.execute(
        "INSERT INTO balances (user_id, available, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET available = available + excluded.available, updated_at = excluded.updated_at",
        (user_id, amount, now))
    await db.execute(
        "INSERT INTO balance_entries (user_id, amount, kind, shift_id, topup_id, comment, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)", (user_id, amount, kind, shift_id, topup_id, comment, now))


async def payment_card(db: Database, user_id: int, method_id: int) -> Method:
    row = await db.fetchone(
        "SELECT * FROM payment_methods WHERE id = ? AND user_id = ? AND purpose = 'payment' AND status = 'active'",
        (method_id, user_id))
    if row is None or not row["token"]:
        raise NotFoundError("Карта не найдена. Привяжите её заново в кошельке.")
    return Method.from_row(row)


def pricing_title(code: str) -> str:
    from .pricing import tariff

    return tariff(code).title


BALANCE_TITLES = {"subscription": "Оплата тарифа", "hire": "Перевод исполнителя в штат", "refund": "Возврат на баланс"}


# --- сервис ----------------------------------------------------------------------------------

class WalletService:
    documents = None  # DocumentService — назначается в Services.build

    def __init__(self, db: Database, clock: Clock, settings: Settings, provider: PaymentProvider | None,
                 escrow: "EscrowService", payouts: "PayoutService", companies: "CompanyService") -> None:
        self.db = db
        self.clock = clock
        self.settings = settings
        self.provider = provider
        self.escrow = escrow
        self.payouts = payouts
        self.companies = companies

    # --- возможности -------------------------------------------------------------------------
    @property
    def cards_enabled(self) -> bool:
        """Привязка карт и выплаты на карту идут через платёжного партнёра."""
        return self.escrow.enabled

    @property
    def topups_enabled(self) -> bool:
        return self.escrow.enabled and self.settings.invoice_recipient is not None

    def _now(self) -> str:
        return self.clock.now().isoformat()

    async def sbp_banks(self) -> list[str]:
        if self.provider is not None:
            try:
                banks = await self.provider.sbp_banks()
                if banks:
                    return banks
            except PaymentError:
                pass
        return list(SBP_BANKS)

    # --- способы оплаты и выплат ----------------------------------------------------------
    async def methods(self, user_id: int, purpose: str) -> list[Method]:
        rows = await self.db.fetchall(
            "SELECT * FROM payment_methods WHERE user_id = ? AND purpose = ? AND status != 'removed' "
            "ORDER BY status = 'pending', is_default DESC, id DESC", (user_id, purpose))
        return [Method.from_row(r) for r in rows]

    async def method(self, user_id: int, method_id: int) -> Method:
        row = await self.db.fetchone(
            "SELECT * FROM payment_methods WHERE id = ? AND user_id = ? AND status != 'removed'", (method_id, user_id))
        if row is None:
            raise NotFoundError("Способ оплаты не найден.")
        return Method.from_row(row)

    async def _check_limit(self, user_id: int, purpose: str) -> None:
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM payment_methods WHERE user_id = ? AND purpose = ? AND status = 'active'",
            (user_id, purpose))
        if row["n"] >= MAX_METHODS:
            raise ConflictError(f"Можно сохранить не больше {MAX_METHODS} способов. Удалите ненужный.")
        await self._expire_pending(user_id)
        pending = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM payment_methods WHERE user_id = ? AND status = 'pending'", (user_id,))
        if pending["n"] >= MAX_PENDING:
            raise ConflictError("Сначала завершите начатую привязку карты или подождите полчаса.")

    async def add_sbp(self, user: User, raw_phone: str, raw_bank: str) -> Method:
        if not user.is_worker:
            raise PermissionDeniedError("Способы выплат добавляют исполнители.")
        phone = normalize_phone(raw_phone)
        bank = clean_bank_name(raw_bank)
        bank = await self._canonical_bank(bank)
        exists = await self.db.fetchone(
            "SELECT id FROM payment_methods WHERE user_id = ? AND purpose = 'payout' AND type = 'sbp' "
            "AND status = 'active' AND phone = ?", (user.id, phone))
        if exists is None:
            await self._check_limit(user.id, PAYOUT)
        method_id = await upsert_sbp(self.db, self._now(), user.id, phone, bank)
        return await self.method(user.id, method_id)

    async def _canonical_bank(self, bank: str) -> str:
        banks = await self.sbp_banks()
        name = bank.lower()
        for known in banks:
            if known.lower() == name:
                return known
        for known in banks:
            low = known.lower()
            if name in low or low in name:
                return known
        # Строго проверяем только по настоящему справочнику СБП платёжного партнёра.
        if self.provider is not None and self.provider.name == "yookassa":
            raise DomainError(f"Банк «{bank}» не найден в СБП. Выберите банк из списка.")
        return bank

    async def start_payout_card(self, user: User) -> tuple[Method, str, datetime]:
        """Сессия виджета для ввода карты. Возвращает одноразовый ключ страницы и срок её действия."""
        if not user.is_worker:
            raise PermissionDeniedError("Способы выплат добавляют исполнители.")
        if not self.cards_enabled:
            raise WalletUnavailable("Выплаты на карту пока не подключены. Добавьте СБП.")
        await self._check_limit(user.id, PAYOUT)
        nonce = secrets.token_urlsafe(32)
        now = self._now()
        method_id = await self.db.execute(
            """INSERT INTO payment_methods (user_id, purpose, type, status, provider, title, provider_ref,
                   created_at, updated_at) VALUES (?, 'payout', 'card', 'pending', ?, 'Карта', ?, ?, ?)""",
            (user.id, self.provider.name, _hash(nonce), now, now))
        expires = self.clock.now() + timedelta(minutes=self.settings.card_session_ttl_min)
        return await self.method(user.id, method_id), nonce, expires

    async def card_form(self, nonce: str) -> Method | None:
        """Страница виджета: действующая сессия по одноразовому ключу или None."""
        if not 20 <= len(nonce) <= 64:
            return None
        row = await self.db.fetchone(
            "SELECT * FROM payment_methods WHERE provider_ref = ? AND status = 'pending' AND purpose = 'payout'",
            (_hash(nonce),))
        if row is None:
            return None
        method = Method.from_row(row)
        if method.created_at + timedelta(minutes=self.settings.card_session_ttl_min) <= self.clock.now():
            return None
        return method

    async def complete_payout_card(self, nonce: str, *, token: str, last4: str, first6: str = "",
                                   card_type: str = "", issuer: str = "") -> Method:
        method = await self.card_form(nonce)
        if method is None:
            raise NotFoundError("Ссылка устарела. Начните привязку карты заново в приложении.")
        if not PAYOUT_TOKEN_RE.match(token):
            raise DomainError("Платёжный сервис вернул некорректные данные карты.")
        if not re.fullmatch(r"\d{4}", last4) or (first6 and not re.fullmatch(r"\d{6}", first6)):
            raise DomainError("Платёжный сервис вернул некорректные данные карты.")
        card_type = card_type.strip() if CARD_TYPE_RE.match(card_type.strip()) else ""
        changed = await self.db.execute_rowcount(
            """UPDATE payment_methods SET status = 'active', token = ?, title = ?, card_last4 = ?, card_type = ?,
                   bank = ?, provider_ref = NULL, updated_at = ? WHERE id = ? AND status = 'pending'""",
            (token, card_title(card_type, last4), last4, card_type, issuer.strip()[:60] or None, self._now(),
             method.id))
        if changed != 1:
            raise NotFoundError("Ссылка устарела. Начните привязку карты заново в приложении.")
        await _make_default(self.db, method.user_id, PAYOUT, method.id)
        return await self.method(method.user_id, method.id)

    async def start_card_binding(self, user: User) -> Method:
        """Работодатель привязывает карту на странице платёжного партнёра."""
        if not user.is_employer:
            raise PermissionDeniedError("Карты для оплаты смен привязывают работодатели.")
        if not self.cards_enabled:
            raise WalletUnavailable("Оплата картой пока не подключена.")
        await self._check_limit(user.id, PAYMENT)
        binding = await self.provider.create_card_binding(idempotence_key=f"bind-{user.id}-{uuid.uuid4().hex}")
        now = self._now()
        method_id = await self.db.execute(
            """INSERT INTO payment_methods (user_id, purpose, type, status, provider, title, provider_ref,
                   confirmation_url, created_at, updated_at) VALUES (?, 'payment', 'card', 'pending', ?, 'Карта', ?, ?, ?, ?)""",
            (user.id, self.provider.name, binding.id, binding.confirmation_url, now, now))
        return await self._apply_binding(await self.method(user.id, method_id), binding)

    async def _apply_binding(self, method: Method, binding: CardBinding) -> Method:
        now = self._now()
        if binding.status == SUCCEEDED and binding.card is not None:
            card = binding.card
            changed = await self.db.execute_rowcount(
                """UPDATE payment_methods SET status = 'active', token = ?, title = ?, card_last4 = ?, card_type = ?,
                       bank = ?, confirmation_url = NULL, updated_at = ? WHERE id = ? AND status = 'pending'""",
                (binding.id, card_title(card.card_type, card.last4), card.last4, card.card_type,
                 card.issuer or None, now, method.id))
            if changed == 1:
                await _make_default(self.db, method.user_id, PAYMENT, method.id)
        elif binding.status == CANCELLED:
            await self.db.execute(
                "UPDATE payment_methods SET status = 'removed', confirmation_url = NULL, updated_at = ? "
                "WHERE id = ? AND status = 'pending'", (now, method.id))
        row = await self.db.fetchone("SELECT * FROM payment_methods WHERE id = ?", (method.id,))
        return Method.from_row(row)

    async def _expire_pending(self, user_id: int) -> None:
        deadline = (self.clock.now() - timedelta(minutes=self.settings.card_session_ttl_min)).isoformat()
        await self.db.execute(
            "UPDATE payment_methods SET status = 'removed', provider_ref = NULL, confirmation_url = NULL "
            "WHERE user_id = ? AND status = 'pending' AND created_at <= ?", (user_id, deadline))

    async def sync_bindings(self, user_id: int) -> None:
        """Пока работодатель вводит карту в браузере, приложение обновляет кошелёк — проверяем статус."""
        await self._expire_pending(user_id)
        if not self.cards_enabled:
            return
        rows = await self.db.fetchall(
            "SELECT * FROM payment_methods WHERE user_id = ? AND purpose = 'payment' AND status = 'pending'",
            (user_id,))
        for row in rows:
            method = Method.from_row(row)
            try:
                binding = await self.provider.get_card_binding(method.provider_ref)
            except PaymentError:
                continue
            await self._apply_binding(method, binding)

    async def set_default(self, user_id: int, method_id: int) -> Method:
        method = await self.method(user_id, method_id)
        if method.status != "active":
            raise ConflictError("Привязка ещё не завершена.")
        await _make_default(self.db, user_id, method.purpose, method.id)
        return await self.method(user_id, method_id)

    async def remove(self, user_id: int, method_id: int) -> None:
        method = await self.method(user_id, method_id)
        await self.db.execute(
            "UPDATE payment_methods SET status = 'removed', token = NULL, provider_ref = NULL, confirmation_url = NULL, "
            "is_default = 0, updated_at = ? WHERE id = ?", (self._now(), method.id))
        if method.type == SBP:
            # Банк из старого профиля (бот) не должен «воскреснуть» как способ выплаты после удаления.
            await self.db.execute("UPDATE users SET payout_bank = NULL WHERE id = ?", (user_id,))
        # Согласие на автопродление давали для этой карты — с удалением карты оно прекращается.
        await self.db.execute("UPDATE users SET autopay_method_id = NULL WHERE id = ? AND autopay_method_id = ?",
                              (user_id, method.id))
        if method.is_default:
            row = await self.db.fetchone(
                "SELECT id FROM payment_methods WHERE user_id = ? AND purpose = ? AND status = 'active' "
                "ORDER BY id DESC LIMIT 1", (user_id, method.purpose))
            if row is not None:
                await _make_default(self.db, user_id, method.purpose, row["id"])

    # --- баланс и пополнение по счёту ------------------------------------------------------
    async def create_topup(self, user: User, amount: int) -> Topup:
        if not user.is_employer:
            raise PermissionDeniedError("Баланс пополняют работодатели.")
        if not self.topups_enabled:
            raise WalletUnavailable("Пополнение по счёту пока не подключено. Оплатите смену картой.")
        if await self.companies.get(user.id) is None:
            raise ConflictError("Сначала заполните реквизиты компании — они нужны для счёта.")
        if not self.settings.topup_min <= amount <= TOPUP_MAX:
            raise DomainError(f"Сумма пополнения — от {self.settings.topup_min:,} до {TOPUP_MAX:,} ₽.".replace(",", " "))
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM topups WHERE user_id = ? AND status = 'awaiting'", (user.id,))
        if row["n"] >= MAX_AWAITING_TOPUPS:
            raise ConflictError("Уже есть несколько неоплаченных счетов. Оплатите или отмените их.")
        now = self._now()
        topup_id = await self.db.execute(
            "INSERT INTO topups (user_id, amount, status, number, created_at) VALUES (?, ?, 'awaiting', ?, ?)",
            (user.id, amount, f"tmp-{uuid.uuid4().hex}", now))
        await self.db.execute("UPDATE topups SET number = ? WHERE id = ?", (f"НС-{topup_id:06d}", topup_id))
        await self._invoice(topup_id)
        return await self._topup(topup_id)

    async def _invoice(self, topup_id: int) -> None:
        if self.documents is not None:
            await self.documents.safe(self.documents.on_topup, topup_id)

    async def _topup(self, topup_id: int) -> Topup:
        row = await self.db.fetchone("SELECT * FROM topups WHERE id = ?", (topup_id,))
        if row is None:
            raise NotFoundError("Счёт не найден.")
        return Topup.from_row(row)

    def purpose(self, topup: Topup) -> str:
        return (f"Пополнение баланса НаСмену по счёту № {topup.number} от {topup.created_at:%d.%m.%Y}. "
                "НДС не облагается.")

    async def topups(self, user_id: int, limit: int = 10) -> list[Topup]:
        rows = await self.db.fetchall("SELECT * FROM topups WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                                      (user_id, limit))
        return [Topup.from_row(r) for r in rows]

    async def cancel_topup(self, user_id: int, topup_id: int) -> Topup:
        topup = await self._topup(topup_id)
        if topup.user_id != user_id:
            raise NotFoundError("Счёт не найден.")
        changed = await self.db.execute_rowcount(
            "UPDATE topups SET status = 'cancelled' WHERE id = ? AND status = 'awaiting'", (topup_id,))
        if changed != 1:
            raise ConflictError("Счёт уже оплачен или отменён.")
        await self._invoice(topup_id)
        return await self._topup(topup_id)

    def _require_admin(self, admin_id: int) -> None:
        if admin_id not in self.settings.admin_ids:
            raise PermissionDeniedError("Недостаточно прав.")

    async def admin_topups(self, admin_id: int, status: str = "awaiting", limit: int = 50) -> list[Topup]:
        self._require_admin(admin_id)
        rows = await self.db.fetchall("SELECT * FROM topups WHERE status = ? ORDER BY id LIMIT ?", (status, limit))
        return [Topup.from_row(r) for r in rows]

    async def confirm_topup(self, admin_id: int, topup_id: int, bank_ref: str = "") -> Topup:
        """Деньги пришли на номинальный счёт (сверка по выписке) — зачисляем на баланс ровно один раз."""
        self._require_admin(admin_id)
        topup = await self._topup(topup_id)
        now = self._now()
        changed = await self.db.execute_rowcount(
            "UPDATE topups SET status = 'paid', paid_at = ?, confirmed_by = ?, bank_ref = ? "
            "WHERE id = ? AND status = 'awaiting'", (now, admin_id, bank_ref[:100] or None, topup_id))
        if changed != 1:
            raise ConflictError("Счёт уже зачислен или отменён.")
        await credit_balance(self.db, now, topup.user_id, topup.amount, kind="topup", topup_id=topup.id,
                             comment=f"Счёт № {topup.number}")
        await self._invoice(topup_id)
        return await self._topup(topup_id)

    # --- сводка и история -------------------------------------------------------------------
    async def employer_wallet(self, user: User, *, history: int = 20) -> EmployerWallet:
        await self.sync_bindings(user.id)
        reserved = await self.db.fetchone(
            """SELECT COALESCE(SUM(d.amount + d.fee), 0) AS n FROM escrow_deposits d
               WHERE d.employer_id = ? AND d.status = 'succeeded'""", (user.id,))
        awaiting = await self.db.fetchone(
            "SELECT COALESCE(SUM(amount), 0) AS n FROM topups WHERE user_id = ? AND status = 'awaiting'", (user.id,))
        return EmployerWallet(
            available=await balance_of(self.db, user.id), reserved=reserved["n"], awaiting=awaiting["n"],
            methods=await self.methods(user.id, PAYMENT), topups=await self.topups(user.id),
            transactions=await self.transactions(user, limit=history))

    async def worker_wallet(self, user: User, *, history: int = 20) -> WorkerWallet:
        await self._expire_pending(user.id)
        earnings = await self.payouts.earnings(user.id, recent=0)
        failed = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM payouts WHERE worker_id = ? AND status = 'pending' AND payout_error IS NOT NULL",
            (user.id,))
        return WorkerWallet(
            guaranteed=await self.escrow.guaranteed_for_worker(user.id), pending=earnings.pending,
            paid=earnings.paid, month=earnings.month, completed=earnings.completed, failed=failed["n"],
            methods=await self.methods(user.id, PAYOUT), transactions=await self.transactions(user, limit=history))

    async def transactions(self, user: User, *, limit: int = 50, offset: int = 0) -> list[Transaction]:
        window = limit + offset
        items = await (self._worker_history(user.id, window) if user.is_worker
                       else self._employer_history(user.id, window))
        items.sort(key=lambda t: (t.at, t.key), reverse=True)
        return items[offset:offset + limit]

    async def _worker_history(self, user_id: int, window: int) -> list[Transaction]:
        rows = await self.db.fetchall(
            """SELECT p.*, s.id AS s_id, s.title AS s_title, m.title AS m_title
               FROM payouts p JOIN bookings b ON b.id = p.booking_id JOIN shifts s ON s.id = b.shift_id
               LEFT JOIN payment_methods m ON m.id = p.method_id
               WHERE p.worker_id = ? ORDER BY COALESCE(p.paid_at, p.created_at) DESC, p.id DESC LIMIT ?""",
            (user_id, window))
        items = []
        for r in rows:
            if r["status"] == "paid":
                status = "done"
            else:
                status = "failed" if r["payout_error"] else "pending"
            items.append(Transaction(
                key=f"payout-{r['id']}", kind="payout", title=f"Оплата смены «{r['s_title']}»"
                + (" · мгновенно" if r["instant"] else ""), amount=r["amount"] - r["instant_fee"],
                status=status, at=_dt(r["paid_at"] or r["created_at"]), shift_id=r["s_id"],
                method_title=r["m_title"], error=r["payout_error"] if status == "failed" else None))
        return items

    async def _employer_history(self, user_id: int, window: int) -> list[Transaction]:
        items: list[Transaction] = []
        rows = await self.db.fetchall(
            """SELECT d.*, s.title AS s_title, m.title AS m_title FROM escrow_deposits d
               JOIN shifts s ON s.id = d.shift_id LEFT JOIN payment_methods m ON m.id = d.method_id
               WHERE d.employer_id = ? ORDER BY d.id DESC LIMIT ?""", (user_id, window))
        for r in rows:
            source = r["source"]
            via = r["m_title"] if source == "card" else "С баланса" if source == "balance" else "Картой"
            status = {"pending": "pending", "succeeded": "held", "settled": "done"}.get(r["status"], "cancelled")
            items.append(Transaction(
                key=f"shift-{r['id']}", kind="shift_payment", title=f"Оплата смены «{r['s_title']}»",
                amount=-(r["amount"] + r["fee"]), status=status, at=_dt(r["paid_at"] or r["created_at"]),
                shift_id=r["shift_id"], method_title=via))
            if r["status"] == "settled" and r["refunded_amount"]:
                items.append(Transaction(
                    key=f"refund-{r['id']}", kind="refund", title=f"Возврат остатка по смене «{r['s_title']}»",
                    amount=r["refunded_amount"], status="done", at=_dt(r["settled_at"]), shift_id=r["shift_id"],
                    method_title="На баланс" if source == "balance" else "На карту"))
        # Тариф и перевод в штат — списания с баланса; возврат платы за непринятое предложение — тоже.
        rows = await self.db.fetchall(
            """SELECT * FROM balance_entries WHERE user_id = ?
                 AND (kind IN ('subscription', 'hire') OR (kind = 'refund' AND shift_id IS NULL))
               ORDER BY id DESC LIMIT ?""", (user_id, window))
        for r in rows:
            items.append(Transaction(
                key=f"balance-{r['id']}", kind=r["kind"], title=r["comment"] or BALANCE_TITLES.get(r["kind"], ""),
                amount=r["amount"], status="done", at=_dt(r["created_at"]), method_title="С баланса"
                if r["amount"] < 0 else "На баланс"))
        rows = await self.db.fetchall(
            """SELECT c.*, m.title AS m_title FROM subscription_charges c
               LEFT JOIN payment_methods m ON m.id = c.method_id
               WHERE c.user_id = ? AND c.status IN ('succeeded', 'pending') ORDER BY c.id DESC LIMIT ?""",
            (user_id, window))
        for r in rows:
            title = pricing_title(r["tariff"])
            items.append(Transaction(
                key=f"autopay-{r['id']}", kind="subscription", title=f"Автопродление тарифа «{title}», 30 дней",
                amount=-r["amount"], status="done" if r["status"] == "succeeded" else "pending",
                at=_dt(r["updated_at"]), method_title=r["m_title"] or "Картой"))
        rows = await self.db.fetchall("SELECT * FROM topups WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                                      (user_id, window))
        for r in rows:
            status = {"awaiting": "pending", "paid": "done"}.get(r["status"], "cancelled")
            items.append(Transaction(
                key=f"topup-{r['id']}", kind="topup", title=f"Пополнение по счёту № {r['number']}",
                amount=r["amount"], status=status, at=_dt(r["paid_at"] or r["created_at"]),
                method_title="Банковский перевод"))
        return items
