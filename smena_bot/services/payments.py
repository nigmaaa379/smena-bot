"""Платёжные провайдеры для «безопасной сделки».

Деньги работодателя хранит не НаСмену, а платёжный партнёр (номинальный счёт / продукт
«Безопасная сделка»). Сервис только даёт команды: принять оплату смены, выплатить исполнителю,
вернуть остаток работодателю. Так требует 161-ФЗ: чужие деньги на своём расчётном счёте держать нельзя.

* FakeProvider — для тестов и локальной разработки, деньги не двигаются.
* YooKassaProvider — ЮKassa «Безопасная сделка» (deals / payments / payouts / refunds).
  Кошелёк: привязка карты работодателя (payment_methods, у нас — только id сохранённого способа),
  выплаты исполнителю на карту по payout_token из виджета ЮKassa (номер карты к нам не попадает).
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
class CardInfo:
    last4: str
    card_type: str = ""      # Visa, MasterCard, Mir…
    first6: str = ""
    issuer: str = ""


@dataclass(frozen=True)
class CardBinding:
    """Привязка карты работодателя у провайдера: id — это и есть токен сохранённого способа оплаты."""

    id: str
    status: str                       # pending | succeeded | cancelled
    confirmation_url: str | None = None
    card: CardInfo | None = None


# Справочник для разработки и подсказок в приложении, если провайдер не отдал список банков СБП.
SBP_BANKS = (
    "Сбербанк", "Т-Банк", "ВТБ", "Альфа-Банк", "Газпромбанк", "Райффайзенбанк", "Озон Банк", "Яндекс Банк",
    "Совкомбанк", "Почта Банк", "ПСБ", "Росбанк", "МТС Банк", "Россельхозбанк", "Уралсиб", "Открытие",
    "Банк РНКБ", "Генбанк", "ЧБРР", "Банк Санкт-Петербург", "Ак Барс", "Хоум Банк", "Ренессанс Банк",
)


@dataclass(frozen=True)
class PayoutResult:
    id: str | None
    status: str                       # pending | succeeded | cancelled
    error: str | None = None


class PaymentProvider(Protocol):
    name: str

    async def create_payment(self, *, total: int, payout_amount: int, description: str,
                             idempotence_key: str, metadata: dict[str, str],
                             payment_method_id: str | None = None) -> PaymentResult: ...

    async def get_payment(self, payment_id: str) -> PaymentResult: ...

    async def charge_saved_card(self, *, amount: int, payment_method_id: str, description: str,
                                idempotence_key: str, metadata: dict[str, str]) -> PaymentResult: ...

    async def cancel_payment(self, payment_id: str, *, idempotence_key: str) -> PaymentResult: ...

    async def refund(self, *, payment_id: str, amount: int, deal_id: str | None, description: str,
                     idempotence_key: str) -> str: ...

    async def create_payout(self, *, amount: int, phone: str, bank: str, deal_id: str | None,
                            description: str, idempotence_key: str, metadata: dict[str, str],
                            payout_token: str | None = None) -> PayoutResult: ...

    async def get_payout(self, payout_id: str) -> PayoutResult: ...

    async def create_card_binding(self, *, idempotence_key: str) -> CardBinding: ...

    async def get_card_binding(self, binding_id: str) -> CardBinding: ...

    async def sbp_banks(self) -> list[str]: ...

    async def create_receipt(self, *, payment_id: str, kind: str, amount: int, description: str,
                             customer: dict[str, str], idempotence_key: str) -> str: ...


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
    bindings: dict[str, CardBinding] = field(default_factory=dict)
    payment_requests: list[dict] = field(default_factory=list)
    declined_cards: set[str] = field(default_factory=set)      # тест: банк отклоняет автоплатёж
    unavailable: bool = False                                  # тест: платёжный сервис не отвечает
    receipts: list[dict] = field(default_factory=list)
    fail_receipts: bool = False                                # тест: касса отклоняет чек
    _keys: dict[str, object] = field(default_factory=dict)
    _ids: itertools.count = field(default_factory=lambda: itertools.count(1))

    async def create_payment(self, *, total, payout_amount, description, idempotence_key, metadata,
                             payment_method_id=None):
        if idempotence_key in self._keys:
            return self.payments[self._keys[idempotence_key]]
        if payment_method_id is not None and payment_method_id not in self.bindings:
            raise PaymentError("Карта не найдена у платёжного сервиса. Привяжите её заново.")
        self.payment_requests.append({"total": total, "payment_method_id": payment_method_id})
        payment_id = f"fake-pay-{next(self._ids)}"
        # Сохранённая карта списывается без перехода на страницу оплаты.
        status = SUCCEEDED if self.auto_succeed or payment_method_id else PENDING
        url = None if status == SUCCEEDED else f"https://pay.example.test/checkout/{payment_id}"
        self.payments[payment_id] = PaymentResult(payment_id, status, url, f"fake-deal-{payment_id}")
        self._keys[idempotence_key] = payment_id
        return self.payments[payment_id]

    async def charge_saved_card(self, *, amount, payment_method_id, description, idempotence_key, metadata):
        if self.unavailable:
            raise PaymentError("Платёжный сервис временно недоступен. Попробуйте позже.")
        if idempotence_key in self._keys:
            return self.payments[self._keys[idempotence_key]]
        if payment_method_id not in self.bindings:
            raise PaymentError("Карта не найдена у платёжного сервиса. Привяжите её заново.")
        self.payment_requests.append({"total": amount, "payment_method_id": payment_method_id, "autopay": True,
                                      "metadata": metadata})
        payment_id = f"fake-pay-{next(self._ids)}"
        status = CANCELLED if payment_method_id in self.declined_cards else SUCCEEDED
        self.payments[payment_id] = PaymentResult(payment_id, status)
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

    async def create_payout(self, *, amount, phone, bank, deal_id, description, idempotence_key, metadata,
                            payout_token=None):
        if idempotence_key in self._keys:
            return self.payouts[self._keys[idempotence_key]]
        request = {"amount": amount, "phone": phone, "bank": bank, "deal_id": deal_id}
        if payout_token:
            request = {"amount": amount, "payout_token": payout_token, "deal_id": deal_id}
        self.payout_requests.append(request)
        payout_id = f"fake-payout-{next(self._ids)}"
        result = (PayoutResult(payout_id, CANCELLED, "Банк получателя отклонил перевод")
                  if self.fail_payouts else PayoutResult(payout_id, SUCCEEDED))
        self.payouts[payout_id] = result
        self._keys[idempotence_key] = payout_id
        return result

    async def get_payout(self, payout_id):
        return self.payouts[payout_id]

    async def create_card_binding(self, *, idempotence_key):
        if idempotence_key in self._keys:
            return self.bindings[self._keys[idempotence_key]]
        binding_id = f"fake-pm-{next(self._ids)}"
        self._keys[idempotence_key] = binding_id
        if self.auto_succeed:
            self.bindings[binding_id] = CardBinding(binding_id, SUCCEEDED, None, CardInfo("4242", "Visa", "424242"))
        else:
            self.bindings[binding_id] = CardBinding(binding_id, PENDING,
                                                    f"https://pay.example.test/bind/{binding_id}")
        return self.bindings[binding_id]

    def complete_binding(self, binding_id: str, *, succeeded: bool = True, last4: str = "4444") -> None:
        """Тест/демо: пользователь ввёл карту на странице платёжного сервиса (или закрыл её)."""
        self.bindings[binding_id] = (CardBinding(binding_id, SUCCEEDED, None, CardInfo(last4, "MasterCard", "555555"))
                                     if succeeded else CardBinding(binding_id, CANCELLED))

    async def get_card_binding(self, binding_id):
        if binding_id not in self.bindings:
            raise PaymentError("Привязка карты не найдена у платёжного сервиса.")
        return self.bindings[binding_id]

    async def sbp_banks(self):
        return list(SBP_BANKS)


# --- ЮKassa -----------------------------------------------------------------------------------
    async def create_receipt(self, *, payment_id, kind, amount, description, customer, idempotence_key):
        if self.fail_receipts:
            raise PaymentError("Касса не приняла чек.")
        for receipt in self.receipts:
            if receipt["key"] == idempotence_key:
                return receipt["id"]
        receipt = {"id": f"fake-receipt-{next(self._ids)}", "key": idempotence_key, "payment_id": payment_id,
                   "kind": kind, "amount": amount, "description": description, "customer": dict(customer)}
        self.receipts.append(receipt)
        return receipt["id"]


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

    def __init__(self, shop_id: str, secret_key: str, return_url: str, *, timeout_s: float = 20,
                 receipt_vat_code: int = 11, receipt_tax_system_code: int = 0) -> None:
        self.shop_id = shop_id
        self.receipt_vat_code = receipt_vat_code            # 11 — НДС 22% (справочник ЮKassa), 1 — без НДС
        self.receipt_tax_system_code = receipt_tax_system_code  # 0 — не передавать (одна СНО в кассе)
        self.secret_key = secret_key
        self.return_url = return_url
        self.timeout_s = timeout_s
        self._banks: dict[str, str] | None = None
        self._bank_names: list[str] | None = None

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

    async def create_payment(self, *, total, payout_amount, description, idempotence_key, metadata,
                             payment_method_id=None):
        deal = await self._call("POST", "/deals", {
            "type": "safe_deal", "fee_moment": "deal_closed", "description": description[:128],
            "metadata": metadata,
        }, idempotence_key=f"{idempotence_key}-deal")
        body = {
            "amount": _money(total),
            "capture": True,
            # Для сохранённой карты подтверждение (3-D Secure) нужно не всегда; если нужно — вернётся ссылка.
            "confirmation": {"type": "redirect", "return_url": self.return_url},
            "description": description[:128],
            "metadata": metadata,
            "deal": {"id": deal["id"], "settlements": [{"type": "payout", "amount": _money(payout_amount)}]},
        }
        if payment_method_id:
            body["payment_method_id"] = payment_method_id
        payment = await self._call("POST", "/payments", body, idempotence_key=idempotence_key)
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

    async def charge_saved_card(self, *, amount, payment_method_id, description, idempotence_key, metadata):
        """Автоплатёж по сохранённой карте — без участия пользователя и без сделки: это выручка сервиса
        (абонентская плата), а не деньги исполнителей. Автоплатежи в магазине включает менеджер ЮKassa."""
        payment = await self._call("POST", "/payments", {
            "amount": _money(amount),
            "capture": True,
            "payment_method_id": payment_method_id,
            "description": description[:128],
            "metadata": metadata,
        }, idempotence_key=idempotence_key)
        return self._payment(payment)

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
            self._bank_names = [item["name"].strip() for item in data.get("items", [])]
        name = bank.strip().lower()
        if name in self._banks:
            return self._banks[name]
        for known, bank_id in self._banks.items():  # «Сбер» ↔ «Сбербанк», «Т-Банк» ↔ «Т-Банк (Тинькофф)»
            if name and (name in known or known in name):
                return bank_id
        return None

    async def create_payout(self, *, amount, phone, bank, deal_id, description, idempotence_key, metadata,
                            payout_token=None):
        body: dict = {"amount": _money(amount), "description": description[:128], "metadata": metadata}
        if payout_token:
            body["payout_token"] = payout_token  # карта из виджета ЮKassa
        else:
            bank_id = await self._bank_id(bank)
            if bank_id is None:
                return PayoutResult(None, CANCELLED, f"Банк «{bank}» не найден в СБП")
            body["payout_destination_data"] = {"type": "sbp", "phone": phone.lstrip("+"), "bank_id": bank_id}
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

    # Привязка карты без списания: POST /payment_methods → страница ЮKassa → способ оплаты сохранён.
    async def create_card_binding(self, *, idempotence_key):
        data = await self._call("POST", "/payment_methods", {
            "type": "bank_card",
            "confirmation": {"type": "redirect", "return_url": self.return_url},
        }, idempotence_key=idempotence_key)
        return self._binding(data)

    async def get_card_binding(self, binding_id):
        return self._binding(await self._call("GET", f"/payment_methods/{binding_id}"))

    @staticmethod
    def _binding(data: dict) -> CardBinding:
        raw = data.get("status", "")
        status = SUCCEEDED if raw == "active" and data.get("saved") else CANCELLED if raw == "inactive" else PENDING
        card = data.get("card") or {}
        info = CardInfo(str(card.get("last4", ""))[-4:], str(card.get("card_type", ""))[:20],
                        str(card.get("first6", ""))[:6], str(card.get("issuer_name", ""))[:60]) if card else None
        confirmation = data.get("confirmation") or {}
        return CardBinding(data["id"], status, confirmation.get("confirmation_url"), info)

    async def sbp_banks(self):
        await self._bank_id("")  # загружает справочник банков СБП один раз
        return sorted(self._bank_names or [])

    async def create_receipt(self, *, payment_id, kind, amount, description, customer, idempotence_key):
        """Чек 54-ФЗ на выручку сервиса — отдельным запросом после платежа или возврата («сначала платёж,
        потом чек»; в «Безопасной сделке» чек выбивается только на комиссию площадки). Требует подключённых
        «Чеков от ЮKassa» или своей онлайн-кассы в личном кабинете."""
        item = {
            "description": description[:128],
            "quantity": "1.000",
            "amount": _money(amount),
            "vat_code": self.receipt_vat_code,
            "payment_mode": "full_payment",
            "payment_subject": "service",
        }
        body = {
            "customer": customer,
            "payment_id": payment_id,
            "type": kind,
            "send": True,
            "items": [item],
            "settlements": [{"type": "cashless", "amount": _money(amount)}],
        }
        if self.receipt_tax_system_code:
            body["tax_system_code"] = self.receipt_tax_system_code
        data = await self._call("POST", "/receipts", body, idempotence_key=idempotence_key)
        return data.get("id", "")


def build_provider(settings) -> PaymentProvider | None:
    if settings.payment_provider == "fake":
        return FakeProvider(auto_succeed=True)
    if settings.payment_provider == "yookassa":
        return YooKassaProvider(settings.yookassa_shop_id, settings.yookassa_secret_key, settings.payment_return_url,
                                receipt_vat_code=settings.receipt_vat_code,
                                receipt_tax_system_code=settings.receipt_tax_system_code)
    return None
