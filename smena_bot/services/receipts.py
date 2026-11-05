"""Чеки 54-ФЗ на выручку сервиса через «Чеки от ЮKassa».

Что пробиваем:
- комиссия сервиса по смене, оплаченной картой (Безопасная сделка: чек — только на комиссию площадки,
  деньги исполнителей проходят через номинальный счёт и в наш чек не входят);
- возврат неиспользованной части комиссии после расчёта по смене (чек возврата прихода);
- автопродление тарифа с сохранённой карты.

Пополнение баланса по счёту (безналичный перевод между организациями без карты) чека не требует,
поэтому смены и тарифы, оплаченные с баланса, сюда не попадают. Схему стоит подтвердить с бухгалтером.

Чек ставится в очередь в той же операции, что и платёж, и сразу отправляется; при сбое кассы
планировщик повторяет отправку, после MAX_ATTEMPTS — ошибка в лог (алерт администраторам).
"""
from __future__ import annotations

import logging

from ..clock import Clock
from ..config import Settings
from ..db import Database
from .payments import PaymentError, PaymentProvider

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 10


class ReceiptService:
    def __init__(self, db: Database, clock: Clock, settings: Settings, provider: PaymentProvider | None) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings
        self.provider = provider

    @property
    def enabled(self) -> bool:
        return bool(self.settings.receipts) and self.provider is not None

    async def enqueue(self, *, source: str, ref_id: int, kind: str, payment_id: str | None, user_id: int,
                      amount: int, description: str) -> None:
        """Поставить чек в очередь (повторный вызов по тому же событию ничего не делает) и попробовать отправить."""
        if not self.enabled or amount <= 0 or not payment_id:
            return
        now = self.clock.now().isoformat()
        inserted = await self.db.execute_rowcount(
            """INSERT OR IGNORE INTO fiscal_receipts (source, ref_id, kind, payment_id, user_id, amount, description,
                   created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (source, ref_id, kind, payment_id, user_id, amount, description[:128], now, now))
        row = await self.db.fetchone("SELECT * FROM fiscal_receipts WHERE source = ? AND ref_id = ? AND kind = ?",
                                     (source, ref_id, kind))
        if row is not None and inserted == 1 and row["status"] == "pending":
            try:
                await self._send(row)
            except Exception:  # чек не должен ломать оплату — повторит планировщик
                log.exception("receipt %s: send failed", row["id"])

    async def customer(self, user_id: int) -> dict[str, str] | None:
        """Куда прислать чек: почта для документов компании → почта входа → телефон. ИНН и название — для юрлиц."""
        result: dict[str, str] = {}
        company = await self.db.fetchone("SELECT inn, full_name, doc_email FROM companies WHERE user_id = ?",
                                         (user_id,))
        if company is not None:
            if company["doc_email"]:
                result["email"] = company["doc_email"]
            if company["inn"]:
                result["inn"] = company["inn"]
            if company["full_name"]:
                result["full_name"] = company["full_name"][:256]
        if "email" not in result:
            identity = await self.db.fetchone(
                "SELECT subject FROM identities WHERE user_id = ? AND provider = 'email' ORDER BY id LIMIT 1",
                (user_id,))
            if identity is not None:
                result["email"] = identity["subject"]
        if "email" not in result:
            user = await self.db.fetchone("SELECT phone FROM users WHERE id = ?", (user_id,))
            phone = "".join(ch for ch in (user["phone"] if user else "") or "" if ch.isdigit())
            if len(phone) == 11:
                result["phone"] = phone
        return result if ("email" in result or "phone" in result) else None

    async def _send(self, row) -> bool:
        now = self.clock.now().isoformat()
        attempts = row["attempts"] + 1
        customer = await self.customer(row["user_id"])
        if customer is None:
            error = "нет e-mail или телефона покупателя"
        else:
            try:
                receipt_id = await self.provider.create_receipt(
                    payment_id=row["payment_id"], kind=row["kind"], amount=row["amount"],
                    description=row["description"], customer=customer,
                    idempotence_key=f"receipt-{row['source']}-{row['ref_id']}-{row['kind']}")
            except PaymentError as err:
                error = err.message
            else:
                await self.db.execute(
                    "UPDATE fiscal_receipts SET status = 'sent', provider_receipt_id = ?, attempts = ?, error = NULL, "
                    "updated_at = ? WHERE id = ?", (receipt_id, attempts, now, row["id"]))
                log.info("receipt %s sent: %s %s ₽ (%s %s)", row["id"], row["kind"], row["amount"],
                         row["source"], row["ref_id"])
                return True
        status = "failed" if attempts >= MAX_ATTEMPTS else "pending"
        await self.db.execute("UPDATE fiscal_receipts SET status = ?, attempts = ?, error = ?, updated_at = ? "
                              "WHERE id = ?", (status, attempts, error, now, row["id"]))
        if status == "failed":
            log.error("Чек %s не отправлен после %s попыток (%s %s, %s ₽): %s — пробейте вручную в ЛК ЮKassa",
                      row["id"], attempts, row["source"], row["ref_id"], row["amount"], error)
        else:
            log.warning("receipt %s: attempt %s failed: %s", row["id"], attempts, error)
        return False

    async def process_pending(self, limit: int = 20) -> int:
        """Фоновая задача: повтор чеков, которые не ушли сразу. Возвращает число отправленных."""
        if not self.enabled:
            return 0
        rows = await self.db.fetchall(
            "SELECT * FROM fiscal_receipts WHERE status = 'pending' ORDER BY id LIMIT ?", (limit,))
        sent = 0
        for row in rows:
            sent += await self._send(row)
        return sent

    async def recent(self, status: str | None = None, limit: int = 50) -> list[dict]:
        if status:
            rows = await self.db.fetchall("SELECT * FROM fiscal_receipts WHERE status = ? ORDER BY id DESC LIMIT ?",
                                          (status, limit))
        else:
            rows = await self.db.fetchall("SELECT * FROM fiscal_receipts ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(row) for row in rows]
