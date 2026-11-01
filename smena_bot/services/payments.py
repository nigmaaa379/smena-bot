"""Платёжные провайдеры для «безопасной сделки».

Деньги работодателя хранит не НаСмену, а платёжный партнёр (номинальный счёт / продукт
«Безопасная сделка»). Сервис только даёт команды: принять оплату смены, выплатить исполнителю,
вернуть остаток работодателю. Так требует 161-ФЗ: чужие деньги на своём расчётном счёте держать нельзя.

* FakeProvider — для тестов и локальной разработки, деньги не двигаются.
* YooKassaProvider — ЮKassa «Безопасная сделка» (deals / payments / payouts / refunds).
  Перед запуском проверить в тестовом магазине ЮKassa: договор, тарифы, лимиты выплат по СБП.
"""
from __future__ import annotations

import asyncio
import itertools
import logging
from dataclasses import dataclass, field
from typing import Protocol

from .errors import DomainError

log = logging.getLogger(__name__)

PENDING, SUCCEEDED, CANCELLED = "pending", "succeeded", "cancelled"


class PaymentError(DomainError):
    """Платёжный сервис недоступен или отклонил операцию. Текст безопасно показывать."""

    code = "payment_unavailable"


@dataclass(frozen=True)
class PaymentResult:
    id: str
    status: str                       # pending | succeeded | cancelled
    confirmation_url: str | None = None
    deal_id: str | None = None


@dataclass(frozen=True)
class PayoutResult:
    id: str | None
    status: str                       # pending | succeeded | cancelled
    error: str | None = None


class PaymentProvider(Protocol):
    name: str

    async def create_payment(self, *, total: int, payout_amount: int, description: str,
                             idempotence_key: str, metadata: dict[str, str]) -> PaymentResult: ...

    async def get_payment(self, payment_id: str) -> PaymentResult: ...

    async def cancel_payment(self, payment_id: str, *, idempotence_key: str) -> PaymentResult: ...

    async def refund(self, *, payment_id: str, amount: int, deal_id: str | None, description: str,
                     idempotence_key: str) -> str: ...

    async def create_payout(self, *, amount: int, phone: str, bank: str, deal_id: str | None,
                            description: str, idempotence_key: str, metadata: dict[str, str]) -> PayoutResult: ...

    async def get_payout(self, payout_id: str) -> PayoutResult: ...


# --- Fake -------------------------------------------------------------------------------------

@dataclass
class FakeProvider:
    """Провайдер-заглушка. auto_succeed=True — оплата проходит сразу (демо и dev-сервер);
    False — платёж ждёт вызова complete(), как будто пользователь ещё на странице оплаты."""

    auto_succeed: bool = True
    fail_payouts: bool = False
    name: str = "fake"
    payments: dict[str, PaymentResult] = field(default_factory=dict)
    refunds: list[tuple[str, int]] = field(default_factory=list)
    payouts: dict[str, PayoutResult] = field(default_factory=dict)
    payout_requests: list[dict] = field(default_factory=list)
    _keys: dict[str, object] = field(default_factory=dict)
    _ids: itertools.count = field(default_factory=lambda: itertools.count(1))

    async def create_payment(self, *, total, payout_amount, description, idempotence_key, metadata):
        if idempotence_key in self._keys:
            return self.payments[self._keys[idempotence_key]]
        payment_id = f"fake-pay-{next(self._ids)}"
        status = SUCCEEDED if self.auto_succeed else PENDING
        url = None if self.auto_succeed else f"https://pay.example.test/checkout/{payment_id}"
        self.payments[payment_id] = PaymentResult(payment_id, status, url, f"fake-deal-{payment_id}")
        self._keys[idempotence_key] = payment_id
        return self.payments[payment_id]

    def complete(self, payment_id: str, *, succeeded: bool = True) -> None:
        """Тест/демо: пользователь оплатил (или закрыл страницу оплаты)."""
        old = self.payments[payment_id]
        self.payments[payment_id] = PaymentResult(old.id, SUCCEEDED if succeeded else CANCELLED, None, old.deal_id)

    async def get_payment(self, payment_id):
        if payment_id not in self.payments:
            raise PaymentError("Платёж не найден у платёжного сервиса.")
        return self.payments[payment_id]

    async def cancel_payment(self, payment_id, *, idempotence_key):
        old = await self.get_payment(payment_id)
        if old.status == PENDING:
            self.payments[payment_id] = PaymentResult(old.id, CANCELLED, None, old.deal_id)
        return self.payments[payment_id]

    async def refund(self, *, payment_id, amount, deal_id, description, idempotence_key):
        if idempotence_key in self._keys:
            return self._keys[idempotence_key]
        refund_id = f"fake-refund-{next(self._ids)}"
        self.refunds.append((payment_id, amount))
        self._keys[idempotence_key] = refund_id
        return refund_id

    async def create_payout(self, *, amount, phone, bank, deal_id, description, idempotence_key, metadata):
        if idempotence_key in self._keys:
            return self.payouts[self._keys[idempotence_key]]
        self.payout_requests.append({"amount": amount, "phone": phone, "bank": bank, "deal_id": deal_id})
        payout_id = f"fake-payout-{next(self._ids)}"
        result = (PayoutResult(payout_id, CANCELLED, "Банк получателя отклонил перевод")
                  if self.fail_payouts else PayoutResult(payout_id, SUCCEEDED))
        self.payouts[payout_id] = result
        self._keys[idempotence_key] = payout_id
        return result

    async def get_payout(self, payout_id):
        return self.payouts[payout_id]


# --- ЮKassa -----------------------------------------------------------------------------------

def _money(rub: int) -> dict[str, str]:
    return {"value": f"{rub}.00", "currency": "RUB"}


def _payment_status(raw: str) -> str:
    if raw == "succeeded":
        return SUCCEEDED
    if raw == "canceled":
        return CANCELLED
    return PENDING  # pending, waiting_for_capture


class YooKassaProvider:
    """ЮKassa «Безопасная сделка»: сделка → платёж работодателя → выплаты исполнителям по СБП
    → возврат остатка. Документация: https://yookassa.ru/developers/solutions-for-platforms/safe-deal

    Требует проверки на тестовом магазине: формат телефона для СБП, коды банков, комиссии."""

    name = "yookassa"
    BASE_URL = "https://api.yookassa.ru/v3"

    def __init__(self, shop_id: str, secret_key: str, return_url: str, *, timeout_s: float = 20) -> None:
        self.shop_id = shop_id
        self.secret_key = secret_key
        self.return_url = return_url
        self.timeout_s = timeout_s
        self._banks: dict[str, str] | None = None

    async def _call(self, method: str, path: str, body: dict | None = None, idempotence_key: str | None = None) -> dict:
        import aiohttp

        headers = {"Content-Type": "application/json"}
        if idempotence_key:
            headers["Idempotence-Key"] = idempotence_key[:64]
        auth = aiohttp.BasicAuth(self.shop_id, self.secret_key)
        timeout = aiohttp.ClientTimeout(total=self.timeout_s)
        try:
            async with aiohttp.ClientSession(auth=auth, timeout=timeout) as session:
                async with session.request(method, self.BASE_URL + path, json=body, headers=headers) as resp:
                    data = await resp.json(content_type=None)
                    if resp.status >= 400:
                        log.warning("yookassa %s %s -> %s %s", method, path, resp.status,
                                    (data or {}).get("description"))
                        raise PaymentError("Платёжный сервис отклонил операцию. Попробуйте позже.")
                    return data or {}
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            log.warning("yookassa %s %s failed: %s", method, path, err)
            raise PaymentError("Платёжный сервис временно недоступен. Попробуйте позже.") from err

    async def create_payment(self, *, total, payout_amount, description, idempotence_key, metadata):
        deal = await self._call("POST", "/deals", {
            "type": "safe_deal", "fee_moment": "deal_closed", "description": description[:128],
            "metadata": metadata,
        }, idempotence_key=f"{idempotence_key}-deal")
        payment = await self._call("POST", "/payments", {
            "amount": _money(total),
            "capture": True,
            "confirmation": {"type": "redirect", "return_url": self.return_url},
            "description": description[:128],
            "metadata": metadata,
            "deal": {"id": deal["id"], "settlements": [{"type": "payout", "amount": _money(payout_amount)}]},
        }, idempotence_key=idempotence_key)
        return self._payment(payment, deal["id"])

    @staticmethod
    def _payment(data: dict, deal_id: str | None = None) -> PaymentResult:
        confirmation = data.get("confirmation") or {}
        return PaymentResult(
            id=data["id"], status=_payment_status(data.get("status", "")),
            confirmation_url=confirmation.get("confirmation_url"),
            deal_id=deal_id or (data.get("deal") or {}).get("id"),
        )

    async def get_payment(self, payment_id):
        return self._payment(await self._call("GET", f"/payments/{payment_id}"))

    async def cancel_payment(self, payment_id, *, idempotence_key):
        current = await self.get_payment(payment_id)
        if current.status != PENDING:
            return current
        # Платёж с capture=true, который пользователь не оплатил, ЮKassa отменит сама по таймауту.
        return current

    async def refund(self, *, payment_id, amount, deal_id, description, idempotence_key):
        body: dict = {"payment_id": payment_id, "amount": _money(amount), "description": description[:250]}
        if deal_id:
            body["deal"] = {"refund_settlements": [{"type": "payout", "amount": _money(amount)}]}
        data = await self._call("POST", "/refunds", body, idempotence_key=idempotence_key)
        return data["id"]

    async def _bank_id(self, bank: str) -> str | None:
        if self._banks is None:
            data = await self._call("GET", "/sbp_banks")
            self._banks = {item["name"].strip().lower(): item["bank_id"] for item in data.get("items", [])}
        name = bank.strip().lower()
        if name in self._banks:
            return self._banks[name]
        for known, bank_id in self._banks.items():  # «Сбер» ↔ «Сбербанк», «Т-Банк» ↔ «Т-Банк (Тинькофф)»
            if name and (name in known or known in name):
                return bank_id
        return None

    async def create_payout(self, *, amount, phone, bank, deal_id, description, idempotence_key, metadata):
        bank_id = await self._bank_id(bank)
        if bank_id is None:
            return PayoutResult(None, CANCELLED, f"Банк «{bank}» не найден в СБП")
        body: dict = {
            "amount": _money(amount),
            "payout_destination_data": {"type": "sbp", "phone": phone.lstrip("+"), "bank_id": bank_id},
            "description": description[:128],
            "metadata": metadata,
        }
        if deal_id:
            body["deal"] = {"id": deal_id}
        return self._payout(await self._call("POST", "/payouts", body, idempotence_key=idempotence_key))

    @staticmethod
    def _payout(data: dict) -> PayoutResult:
        status = _payment_status(data.get("status", ""))
        details = data.get("cancellation_details") or {}
        error = f"Выплата отклонена: {details.get('reason', 'причина не указана')}" if status == CANCELLED else None
        return PayoutResult(data.get("id"), status, error)

    async def get_payout(self, payout_id):
        return self._payout(await self._call("GET", f"/payouts/{payout_id}"))


def build_provider(settings) -> PaymentProvider | None:
    if settings.payment_provider == "fake":
        return FakeProvider(auto_succeed=True)
    if settings.payment_provider == "yookassa":
        return YooKassaProvider(settings.yookassa_shop_id, settings.yookassa_secret_key, settings.payment_return_url)
    return None
