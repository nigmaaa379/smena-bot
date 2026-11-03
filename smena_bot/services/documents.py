"""Документы сервиса и простая электронная подпись (ПЭП, 63-ФЗ).

- «Принятие оферты» — пользователь принимает редакцию оферты кнопкой «Принимаю».
- «Договор оказания услуг» по смене — заключается при записи исполнителя: заказчик подписал условия,
  опубликовав смену, исполнитель — нажав «Записаться».
- «Акт об оказании услуг» — после подтверждения смены (подписывает заказчик), автоприёмки или решения спора;
  исполнитель подписывает акт в приложении.
- «Счёт на оплату» — пополнение баланса компании.

Содержимое документа фиксируется снимком (JSON) в момент создания: реквизиты сторон и условия смены
не меняются задним числом. Подпись хранит контрольную сумму снимка, время, способ входа, сессию, IP
и устройство. PDF строится из снимка по запросу."""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import hmac
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from ..categories import plain_title
from .companies import SIGNATORY_BASES
from .errors import ConflictError, DomainError, NotFoundError
from .legal import OFFER_TITLE, OFFER_VERSION, offer_hash, offer_sections, offer_url, operator_line
from .pdf import PdfSpec, money, render_pdf, rubles_in_words
from .tax import FORM_TITLES

log = logging.getLogger(__name__)

KINDS = ("offer", "contract", "act", "invoice")
KIND_TITLES = {"offer": "Принятие оферты", "contract": "Договор оказания услуг", "act": "Акт об оказании услуг",
               "invoice": "Счёт на оплату"}
METHOD_TITLES = {
    "offer_accept": "кнопка «Принимаю» в приложении",
    "shift_publish": "публикация смены в аккаунте заказчика",
    "booking": "кнопка «Записаться» на смену",
    "confirm": "подтверждение смены в аккаунте заказчика",
    "sign": "кнопка «Подписать» в разделе «Документы»",
}
AUTH_TITLES = {"telegram": "Telegram", "yandex": "Яндекс ID", "vk": "VK ID", "apple": "Apple",
               "email": "код из письма", "phone": "код из SMS"}
LINK_TTL = timedelta(minutes=10)


class OfferRequired(DomainError):
    code = "offer_required"


@dataclass(frozen=True)
class SignContext:
    """Обстоятельства подписания: откуда пришло действие пользователя."""

    channel: str = "telegram"        # app | telegram
    session_id: int | None = None
    auth_method: str = ""
    ip: str = ""
    user_agent: str = ""


# API кладёт сюда данные запроса (см. middlewares.auth_middleware); в боте — значение по умолчанию.
SIGN_CONTEXT: contextvars.ContextVar[SignContext | None] = contextvars.ContextVar("sign_context", default=None)


@dataclass(frozen=True)
class Signature:
    party: str                 # worker | employer
    user_id: int
    signer: str                # «Иванов Иван Иванович» / «Генеральный директор Петров П. П., ООО «Ромашка»»
    method: str
    channel: str
    auth_method: str
    session_id: int | None
    ip: str
    user_agent: str
    content_hash: str
    signed_at: datetime

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "Signature":
        return cls(party=row["party"], user_id=row["user_id"], signer=row["signer"], method=row["method"],
                   channel=row["channel"], auth_method=row["auth_method"], session_id=row["session_id"],
                   ip=row["ip"], user_agent=row["user_agent"], content_hash=row["content_hash"],
                   signed_at=datetime.fromisoformat(row["signed_at"]))

    @property
    def how(self) -> str:
        text = METHOD_TITLES.get(self.method, self.method)
        if self.channel == "app":
            via = AUTH_TITLES.get(self.auth_method, self.auth_method)
            text += f"; вход в приложение: {via}" if via else "; приложение «НаСмену»"
            if self.session_id:
                text += f", сессия № {self.session_id}"
        elif self.channel == "telegram":
            text += "; Telegram-бот «НаСмену»"
        return text


@dataclass(frozen=True)
class Document:
    id: int
    kind: str
    number: str
    title: str
    status: str                # signed | awaiting | cancelled | issued | paid
    employer_id: int | None
    worker_id: int | None
    shift_id: int | None
    booking_id: int | None
    topup_id: int | None
    amount: int
    content: dict
    content_hash: str
    version: str
    created_at: datetime
    updated_at: datetime
    signatures: tuple[Signature, ...] = field(default=())

    @classmethod
    def from_row(cls, row: Mapping[str, Any], signatures=()) -> "Document":
        return cls(id=row["id"], kind=row["kind"], number=row["number"], title=row["title"], status=row["status"],
                   employer_id=row["employer_id"], worker_id=row["worker_id"], shift_id=row["shift_id"],
                   booking_id=row["booking_id"], topup_id=row["topup_id"], amount=row["amount"],
                   content=json.loads(row["content"]), content_hash=row["content_hash"], version=row["version"],
                   created_at=datetime.fromisoformat(row["created_at"]),
                   updated_at=datetime.fromisoformat(row["updated_at"]), signatures=tuple(signatures))

    def signature(self, party: str) -> Signature | None:
        return next((s for s in self.signatures if s.party == party), None)

    @property
    def status_title(self) -> str:
        if self.status == "cancelled":
            return "Расторгнут" if self.kind == "contract" else "Отменён"
        if self.kind == "act" and self.status == "awaiting":
            return "Ждёт подписи исполнителя" if self.signature("worker") is None else "Ждёт подписи заказчика"
        return {"signed": "Подписан", "awaiting": "Ждёт подписи", "issued": "Ждёт оплаты",
                "paid": "Оплачен"}.get(self.status, self.status)


def canonical_hash(content: dict) -> str:
    raw = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _date(value: datetime) -> str:
    return value.strftime("%d.%m.%Y")


def _dt(value: str | None) -> str:
    return datetime.fromisoformat(value).strftime("%d.%m.%Y %H:%M") if value else "—"


class DocumentService:
    def __init__(self, db, clock, settings, users, companies, shifts, bookings) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings
        self.users = users
        self.companies = companies
        self.shifts = shifts
        self.bookings = bookings
        self.wallet = None          # назначается в Services.build (назначение платежа по счёту)
        self.tz = ZoneInfo(settings.timezone)
        self._link_key = hashlib.sha256(b"documents-link:" + settings.bot_token.encode()).digest()

    async def safe(self, fn, *args, **kwargs):
        """Документы не должны ломать основное действие (запись, подтверждение): сбой — в лог."""
        try:
            return await fn(*args, **kwargs)
        except Exception:
            log.exception("document hook %s failed", getattr(fn, "__name__", fn))
            return None

    # --- чтение ---------------------------------------------------------------------------------

    async def _load(self, row) -> Document:
        sigs = await self.db.fetchall("SELECT * FROM signatures WHERE document_id = ? ORDER BY id", (row["id"],))
        return Document.from_row(row, [Signature.from_row(s) for s in sigs])

    async def get(self, doc_id: int) -> Document | None:
        row = await self.db.fetchone("SELECT * FROM documents WHERE id = ?", (doc_id,))
        return await self._load(row) if row else None

    async def _by_number(self, number: str) -> Document | None:
        row = await self.db.fetchone("SELECT * FROM documents WHERE number = ?", (number,))
        return await self._load(row) if row else None

    async def get_for(self, user_id: int, doc_id: int) -> Document:
        doc = await self.get(doc_id)
        if doc is None or (user_id not in (doc.employer_id, doc.worker_id) and user_id not in self.settings.admin_ids):
            raise NotFoundError("Документ не найден.")
        return doc

    async def list_for(self, user_id: int, *, kind: str | None = None, booking_id: int | None = None,
                       topup_id: int | None = None, offset: int = 0, limit: int = 50) -> list[Document]:
        where, params = ["(employer_id = ? OR worker_id = ?)"], [user_id, user_id]
        if kind:
            where.append("kind = ?")
            params.append(kind)
        if booking_id is not None:
            where.append("booking_id = ?")
            params.append(booking_id)
        if topup_id is not None:
            where.append("topup_id = ?")
            params.append(topup_id)
        rows = await self.db.fetchall(
            f"SELECT * FROM documents WHERE {' AND '.join(where)} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset))
        return [await self._load(r) for r in rows]

    async def invoice_id(self, topup_id: int) -> int | None:
        row = await self.db.fetchone("SELECT id FROM documents WHERE kind = 'invoice' AND topup_id = ?", (topup_id,))
        return row["id"] if row else None

    async def awaiting_count(self, user_id: int) -> int:
        """Сколько актов ждут подписи пользователя — бейдж в приложении."""
        row = await self.db.fetchone(
            """SELECT COUNT(*) AS n FROM documents d WHERE d.kind = 'act' AND d.status = 'awaiting'
                 AND ((d.worker_id = ? AND NOT EXISTS (SELECT 1 FROM signatures s WHERE s.document_id = d.id
                                                       AND s.party = 'worker')))""", (user_id,))
        return row["n"] if row else 0

    def party_of(self, user_id: int, doc: Document) -> str | None:
        if doc.worker_id == user_id:
            return "worker"
        if doc.employer_id == user_id:
            return "employer"
        return None

    def can_sign(self, user_id: int, doc: Document) -> bool:
        party = self.party_of(user_id, doc)
        return doc.kind == "act" and doc.status != "cancelled" and party is not None and doc.signature(party) is None

    # --- запись -----------------------------------------------------------------------------------

    async def _insert(self, *, kind: str, number: str, title: str, status: str, content: dict, amount: int = 0,
                      employer_id=None, worker_id=None, shift_id=None, booking_id=None, topup_id=None,
                      version: str = "") -> tuple[Document, bool]:
        now = self.clock.now().isoformat()
        content_hash = canonical_hash(content)
        cur = await self.db.conn.execute(
            """INSERT OR IGNORE INTO documents (kind, number, title, status, employer_id, worker_id, shift_id,
                   booking_id, topup_id, amount, content, content_hash, version, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (kind, number, title, status, employer_id, worker_id, shift_id, booking_id, topup_id, amount,
             json.dumps(content, ensure_ascii=False, sort_keys=True), content_hash, version, now, now))
        await self.db.conn.commit()
        doc = await self._by_number(number)
        assert doc is not None
        return doc, cur.rowcount == 1

    async def _sign(self, doc: Document, *, party: str, user_id: int, signer: str, method: str,
                    at: datetime | None = None, context: SignContext | None = None) -> bool:
        context = context if context is not None else (SIGN_CONTEXT.get() or SignContext())
        signed_at = (at or self.clock.now()).isoformat()
        cur = await self.db.conn.execute(
            """INSERT OR IGNORE INTO signatures (document_id, party, user_id, signer, method, channel, auth_method,
                   session_id, ip, user_agent, content_hash, signed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (doc.id, party, user_id, signer, method, context.channel, context.auth_method, context.session_id,
             context.ip[:64], context.user_agent[:200], doc.content_hash, signed_at))
        await self.db.conn.commit()
        return cur.rowcount == 1

    async def _set_status(self, doc_id: int, status: str) -> None:
        await self.db.execute("UPDATE documents SET status = ?, updated_at = ? WHERE id = ?",
                              (status, self.clock.now().isoformat(), doc_id))

    # --- оферта -----------------------------------------------------------------------------------

    def offer_number(self, user_id: int) -> str:
        return f"ОФ-{user_id}-{OFFER_VERSION.replace('-', '')}"

    async def offer_status(self, user_id: int) -> dict:
        doc = await self._by_number(self.offer_number(user_id))
        return {"version": OFFER_VERSION, "accepted": doc is not None, "url": offer_url(self.settings),
                "accepted_at": doc.signatures[0].signed_at.replace(tzinfo=self.tz).isoformat()
                if doc and doc.signatures else None,
                "required": bool(self.settings.offer_required)}

    async def require_offer(self, user_id: int) -> None:
        if not self.settings.offer_required:
            return
        if await self._by_number(self.offer_number(user_id)) is None:
            raise OfferRequired("Примите условия оферты сервиса — это займёт минуту: «Профиль» → «Документы».")

    async def accept_offer(self, user_id: int, version: str) -> Document:
        if version != OFFER_VERSION:
            raise ConflictError("Оферта обновилась — откройте новую редакцию и примите её.")
        user = await self.users.require(user_id)
        party = "worker" if user.is_worker else "employer"
        company = None if user.is_worker else await self.companies.get(user_id)
        content = {
            "version": OFFER_VERSION, "title": OFFER_TITLE, "text_sha256": offer_hash(self.settings),
            "url": offer_url(self.settings), "operator": operator_line(self.settings),
            "user": {"role": party, "name": company.full_name if company else user.full_name,
                     "inn": company.inn if company else user.inn},
        }
        doc, _ = await self._insert(kind="offer", number=self.offer_number(user_id), title=f"Принятие оферты, редакция {OFFER_VERSION}",
                                    status="signed", content=content, version=OFFER_VERSION,
                                    worker_id=user_id if party == "worker" else None,
                                    employer_id=user_id if party == "employer" else None)
        await self._sign(doc, party=party, user_id=user_id, signer=content["user"]["name"], method="offer_accept")
        return await self.get(doc.id)

    # --- договор и акт по смене -------------------------------------------------------------------

    def _employer_part(self, company, user) -> dict:
        if company is None:
            return {"name": user.company_name or user.full_name, "short_name": user.company_name or user.full_name,
                    "inn": user.inn, "kpp": "", "ogrn": "", "address": "", "signatory": user.full_name,
                    "position": "", "basis": "", "bank": "", "bik": "", "account": "", "corr": "", "email": "",
                    "phone": user.phone}
        basis = SIGNATORY_BASES.get(company.signatory_basis, company.signatory_basis)
        if company.signatory_basis == "power_of_attorney" and company.signatory_doc:
            basis = f"Доверенность {company.signatory_doc}"
        return {"name": company.full_name, "short_name": company.short_name, "inn": company.inn,
                "kpp": company.kpp, "ogrn": company.ogrn, "address": company.legal_address,
                "signatory": company.signatory_name, "position": company.signatory_position, "basis": basis,
                "bank": company.bank_name, "bik": company.bik, "account": company.account,
                "corr": company.corr_account, "email": company.doc_email, "phone": user.phone}

    @staticmethod
    def _worker_part(worker) -> dict:
        return {"name": worker.full_name, "inn": worker.inn, "phone": worker.phone,
                "tax_form": FORM_TITLES.get(worker.tax_form or "npd", "Самозанятый (НПД)"),
                "ogrnip": worker.tax_ogrnip or ""}

    @staticmethod
    def _employer_signer(part: dict) -> str:
        who = " ".join(x for x in (part.get("position", ""), part.get("signatory", "")) if x)
        return f"{who}, {part['short_name']}" if who else part["short_name"]

    async def _shift_created_at(self, shift_id: int) -> datetime:
        row = await self.db.fetchone("SELECT created_at FROM shifts WHERE id = ?", (shift_id,))
        return datetime.fromisoformat(row["created_at"]) if row else self.clock.now()

    def _shift_part(self, shift) -> dict:
        return {"id": shift.id, "title": shift.title, "category": plain_title(shift.category), "city": shift.city,
                "region": shift.region, "address": shift.address, "starts_at": shift.starts_at.isoformat(),
                "ends_at": shift.ends_at.isoformat(), "pay": shift.pay, "description": shift.description[:500]}

    async def on_booked(self, booking_id: int) -> Document | None:
        booking = await self.bookings.require(booking_id)
        shift = await self.shifts.require(booking.shift_id)
        worker = await self.users.require(booking.worker_id)
        employer_user = await self.users.require(shift.employer_id)
        employer = self._employer_part(await self.companies.get(shift.employer_id), employer_user)
        content = {"number": f"Д-{booking.id:06d}", "date": booking.created_at.isoformat(),
                   "offer_version": OFFER_VERSION, "operator": operator_line(self.settings),
                   "employer": employer, "worker": self._worker_part(worker), "shift": self._shift_part(shift),
                   "booking_id": booking.id}
        doc, fresh = await self._insert(kind="contract", number=content["number"],
                                        title=f"Договор оказания услуг № {content['number']}", status="signed",
                                        content=content, amount=shift.pay, employer_id=shift.employer_id,
                                        worker_id=worker.id, shift_id=shift.id, booking_id=booking.id,
                                        version=OFFER_VERSION)
        if fresh:
            await self._sign(doc, party="employer", user_id=shift.employer_id, signer=self._employer_signer(employer),
                             method="shift_publish", at=await self._shift_created_at(shift.id),
                             context=SignContext(channel=""))
            await self._sign(doc, party="worker", user_id=worker.id, signer=worker.full_name, method="booking",
                             at=booking.created_at)
        return await self.get(doc.id)

    async def on_booking_cancelled(self, booking_id: int) -> None:
        await self.db.execute(
            "UPDATE documents SET status = 'cancelled', updated_at = ? WHERE booking_id = ? AND kind = 'contract' "
            "AND status != 'cancelled'", (self.clock.now().isoformat(), booking_id))

    async def on_shift_cancelled(self, shift_id: int) -> None:
        await self.db.execute(
            """UPDATE documents SET status = 'cancelled', updated_at = ? WHERE shift_id = ? AND kind = 'contract'
                 AND status != 'cancelled' AND booking_id IN
                     (SELECT id FROM bookings WHERE shift_id = ? AND status = 'shift_cancelled')""",
            (self.clock.now().isoformat(), shift_id, shift_id))

    async def on_completed(self, booking_id: int, accepted_by: str) -> Document | None:
        """accepted_by: confirm — заказчик подтвердил, auto — приёмка по истечении срока, dispute — решение спора."""
        payout = await self.db.fetchone("SELECT amount FROM payouts WHERE booking_id = ?", (booking_id,))
        if payout is None or payout["amount"] <= 0:
            return None
        booking = await self.bookings.require(booking_id)
        shift = await self.shifts.require(booking.shift_id)
        contract = await self._by_number(f"Д-{booking.id:06d}")
        if contract is not None:
            employer, worker = contract.content["employer"], contract.content["worker"]
        else:
            employer_user = await self.users.require(shift.employer_id)
            employer = self._employer_part(await self.companies.get(shift.employer_id), employer_user)
            worker = self._worker_part(await self.users.require(booking.worker_id))
        content = {"number": f"А-{booking.id:06d}", "date": self.clock.now().isoformat(),
                   "contract": contract.number if contract else None, "offer_version": OFFER_VERSION,
                   "employer": employer, "worker": worker, "shift": self._shift_part(shift),
                   "checkin_at": booking.checkin_at.isoformat() if booking.checkin_at else None,
                   "checkout_at": booking.checkout_at.isoformat() if booking.checkout_at else None,
                   "amount": payout["amount"], "accepted_by": accepted_by, "booking_id": booking.id}
        doc, fresh = await self._insert(kind="act", number=content["number"],
                                        title=f"Акт об оказании услуг № {content['number']}", status="awaiting",
                                        content=content, amount=payout["amount"], employer_id=shift.employer_id,
                                        worker_id=booking.worker_id, shift_id=shift.id, booking_id=booking.id,
                                        version=OFFER_VERSION)
        if fresh and accepted_by == "confirm":
            await self._sign(doc, party="employer", user_id=shift.employer_id,
                             signer=self._employer_signer(employer), method="confirm")
        return await self._refresh_act(doc.id)

    async def _refresh_act(self, doc_id: int) -> Document:
        doc = await self.get(doc_id)
        employer_ok = doc.signature("employer") is not None or doc.content.get("accepted_by") in ("auto", "dispute")
        status = "signed" if doc.signature("worker") is not None and employer_ok else "awaiting"
        if status != doc.status:
            await self._set_status(doc.id, status)
            doc = await self.get(doc_id)
        return doc

    async def sign(self, user_id: int, doc_id: int) -> Document:
        doc = await self.get_for(user_id, doc_id)
        party = self.party_of(user_id, doc)
        if doc.kind != "act":
            raise ConflictError("Этот документ не нужно подписывать отдельно.")
        if doc.status == "cancelled":
            raise ConflictError("Документ отменён.")
        if party is None or doc.signature(party) is not None:
            raise ConflictError("Документ уже подписан вами.")
        signer = doc.content["worker"]["name"] if party == "worker" else self._employer_signer(doc.content["employer"])
        await self._sign(doc, party=party, user_id=user_id, signer=signer, method="sign")
        return await self._refresh_act(doc.id)

    # --- счёт на пополнение -----------------------------------------------------------------------

    async def on_topup(self, topup_id: int) -> Document | None:
        row = await self.db.fetchone("SELECT * FROM topups WHERE id = ?", (topup_id,))
        if row is None:
            return None
        from .wallet import Topup
        topup = Topup.from_row(row)
        status = {"awaiting": "issued", "paid": "paid", "cancelled": "cancelled"}[topup.status]
        existing = await self._by_number(topup.number)
        if existing is not None:
            if existing.status != status:
                await self._set_status(existing.id, status)
            return await self.get(existing.id)
        user = await self.users.require(topup.user_id)
        payer = self._employer_part(await self.companies.get(topup.user_id), user)
        content = {"number": topup.number, "date": topup.created_at.isoformat(), "amount": topup.amount,
                   "recipient": self.settings.invoice_recipient,
                   "purpose": self.wallet.purpose(topup) if self.wallet else f"Пополнение баланса по счёту {topup.number}",
                   "payer": payer}
        doc, _ = await self._insert(kind="invoice", number=topup.number, title=f"Счёт на оплату № {topup.number}",
                                    status=status, content=content, amount=topup.amount, employer_id=topup.user_id,
                                    topup_id=topup.id)
        return doc

    # --- PDF и ссылки -----------------------------------------------------------------------------

    def _sig(self, doc_id: int, exp: int) -> str:
        return hmac.new(self._link_key, f"{doc_id}:{exp}".encode(), hashlib.sha256).hexdigest()[:40]

    def link(self, doc_id: int) -> tuple[str, datetime]:
        expires = self.clock.now() + LINK_TTL
        exp = int(expires.replace(tzinfo=self.tz).timestamp())
        url = f"{self.settings.public_url.rstrip('/')}/api/v1/documents/{doc_id}/pdf?exp={exp}&sig={self._sig(doc_id, exp)}"
        return url, expires

    def verify(self, doc_id: int, exp: str, sig: str) -> bool:
        try:
            exp_ts = int(exp)
        except (TypeError, ValueError):
            return False
        if exp_ts < int(self.clock.now().replace(tzinfo=self.tz).timestamp()):
            return False
        return hmac.compare_digest(self._sig(doc_id, exp_ts), sig or "")

    def filename(self, doc: Document) -> str:
        return f"{KIND_TITLES[doc.kind]} {doc.number}.pdf"

    async def pdf(self, doc: Document) -> bytes:
        spec = self.spec(doc)
        s = self.settings
        return await asyncio.to_thread(render_pdf, spec, font_regular=s.pdf_font, font_bold=s.pdf_font_bold)

    # --- вёрстка ----------------------------------------------------------------------------------

    def _signature_block(self, doc: Document, party: str, heading: str) -> tuple[str, list[str]]:
        sig = doc.signature(party)
        if sig is None:
            if doc.kind == "act" and party == "employer" and doc.content.get("accepted_by") == "auto":
                return heading, ["Услуги приняты без возражений: заказчик не подтвердил смену и не открыл спор "
                                 f"в течение {self.settings.auto_confirm_after_h} ч после её окончания "
                                 "(раздел 5 оферты)."]
            if doc.kind == "act" and party == "employer" and doc.content.get("accepted_by") == "dispute":
                return heading, ["Приёмка по решению поддержки НаСмену по спору (раздел 5 оферты)."]
            return heading, ["Не подписан."]
        lines = [f"Подписано простой электронной подписью: {sig.signer}",
                 f"Дата и время: {sig.signed_at:%d.%m.%Y %H:%M} МСК",
                 f"Способ: {sig.how}", f"Аккаунт № {sig.user_id}"]
        if sig.ip:
            lines.append(f"IP-адрес: {sig.ip}")
        lines.append(f"Контрольная сумма документа (SHA-256): {sig.content_hash}")
        return heading, lines

    @staticmethod
    def _employer_kv(e: dict) -> list[tuple[str, str]]:
        rows = [("Заказчик", e["name"]), ("ИНН / КПП", " / ".join(x for x in (e["inn"], e["kpp"]) if x)),
                ("ОГРН / ОГРНИП", e["ogrn"]), ("Адрес", e["address"])]
        if e.get("signatory"):
            rows.append(("Подписант", ", ".join(x for x in (e["position"], e["signatory"]) if x)
                         + (f" (основание: {e['basis']})" if e.get("basis") else "")))
        if e.get("account"):
            rows.append(("Банк", f"{e['bank']}, БИК {e['bik']}, р/с {e['account']}, к/с {e['corr']}"))
        if e.get("email"):
            rows.append(("Почта для документов", e["email"]))
        return rows

    @staticmethod
    def _worker_kv(w: dict) -> list[tuple[str, str]]:
        rows = [("Исполнитель", w["name"]), ("ИНН", w["inn"]), ("Статус", w["tax_form"])]
        if w.get("ogrnip"):
            rows.append(("ОГРНИП", w["ogrnip"]))
        rows.append(("Телефон", w["phone"]))
        return rows

    def spec(self, doc: Document) -> PdfSpec:
        c = doc.content
        footer = f"НаСмену · {KIND_TITLES[doc.kind]} № {doc.number} · SHA-256 {doc.content_hash[:16]}…"
        created = doc.created_at.replace(tzinfo=self.tz)
        if doc.kind == "offer":
            blocks: list[tuple[str, Any]] = [
                ("kv", [("Пользователь", c["user"]["name"]), ("ИНН", c["user"]["inn"]),
                        ("Роль", "Исполнитель" if c["user"]["role"] == "worker" else "Заказчик"),
                        ("Редакция оферты", c["version"]), ("Текст", c["url"]),
                        ("SHA-256 текста", c["text_sha256"])]),
                ("p", "Пользователь принял условия оферты сервиса «НаСмену» и соглашения об использовании простой "
                      "электронной подписи в редакции, текст которой приведён ниже."),
            ]
            for heading, paragraphs in offer_sections(self.settings):
                blocks.append(("h", heading))
                blocks.extend(("p", p) for p in paragraphs)
            party = c["user"]["role"]
            return PdfSpec(title=OFFER_TITLE, subtitle=f"№ {doc.number} от {_date(doc.created_at)}", blocks=blocks,
                           signatures=[self._signature_block(doc, party, "Пользователь")], footer=footer,
                           created=created, keywords=doc.content_hash)
        if doc.kind == "invoice":
            r = c.get("recipient") or {}
            p = c["payer"]
            blocks = [
                ("kv", [("Получатель", r.get("name", "")), ("ИНН / КПП", " / ".join(x for x in (r.get("inn", ""), r.get("kpp", "")) if x)),
                        ("Банк получателя", r.get("bank", "")), ("БИК", r.get("bik", "")),
                        ("Расчётный счёт", r.get("account", "")), ("Корр. счёт", r.get("corr", ""))]
                 if r else [("Получатель", "Реквизиты сообщит поддержка НаСмену")]),
                ("kv", [("Плательщик", p["name"]), ("ИНН / КПП", " / ".join(x for x in (p["inn"], p["kpp"]) if x)),
                        ("Адрес", p["address"])]),
                ("table", (("№", "Наименование", "Кол-во", "Сумма"),
                           [("1", "Пополнение баланса в сервисе «НаСмену» для оплаты смен", "1", money(c["amount"]))],
                           (10, 104, 20, 40))),
                ("total", f"Итого к оплате: {money(c['amount'])} Без НДС."),
                ("p", f"Сумма прописью: {rubles_in_words(c['amount'])}."),
                ("h", "Назначение платежа"),
                ("p", c["purpose"]),
                ("small", "Оплачивайте с расчётного счёта компании-плательщика, назначение платежа укажите точно как "
                          "в счёте. Деньги зачисляются на баланс после поступления. Счёт действителен 10 банковских дней."),
            ]
            if doc.status == "paid":
                blocks.append(("total", "Счёт оплачен."))
            elif doc.status == "cancelled":
                blocks.append(("total", "Счёт отменён — не оплачивайте его."))
            return PdfSpec(title=f"Счёт на оплату № {doc.number}", subtitle=f"от {_date(doc.created_at)}",
                           blocks=blocks, footer=footer, created=created, keywords=doc.content_hash)

        e, w, s = c["employer"], c["worker"], c["shift"]
        when = f"{_dt(s['starts_at'])} — {datetime.fromisoformat(s['ends_at']):%H:%M}"
        if datetime.fromisoformat(s["starts_at"]).date() != datetime.fromisoformat(s["ends_at"]).date():
            when = f"{_dt(s['starts_at'])} — {_dt(s['ends_at'])}"
        if doc.kind == "contract":
            blocks = [
                ("p", f"{e['name']} (Заказчик) и {w['name']}, {w['tax_form'].lower()} (Исполнитель), "
                      "заключили договор оказания услуг на условиях оферты сервиса «НаСмену» "
                      f"(редакция {c['offer_version']}) и условиях смены ниже."),
                ("h", "1. Услуги"),
                ("kv", [("Смена", f"№ {s['id']} «{s['title']}»"), ("Вид услуг", s["category"]),
                        ("Место", f"{s['city']}, {s['address']}"), ("Дата и время", when),
                        ("Стоимость услуг", f"{money(s['pay'])} ({rubles_in_words(s['pay'])}), НДС не облагается")]
                 + ([("Описание", s["description"])] if s.get("description") else [])),
                ("h", "2. Основные условия"),
                ("p", "2.1. Исполнитель оказывает услуги лично, своими силами, в указанные место и время. Исполнитель "
                      "отмечает приход и уход в сервисе; Заказчик обеспечивает доступ на объект и инструктаж."),
                ("p", "2.2. Заказчик заранее внёс оплату услуг через платёжного партнёра (ЮKassa, «Безопасная сделка»). "
                      "Оплата перечисляется Исполнителю после подтверждения смены Заказчиком или автоматически через "
                      f"{self.settings.auto_confirm_after_h} ч после окончания смены, если Заказчик не открыл спор."),
                ("p", "2.3. Приёмка оформляется актом об оказании услуг в сервисе. Споры рассматривает поддержка "
                      "сервиса по правилам оферты."),
                ("p", f"2.4. Исполнитель вправе отказаться от смены без последствий не позднее чем за "
                      f"{self.settings.free_cancel_hours} ч до её начала; Заказчик — отменить смену до её начала "
                      "с возвратом оплаты."),
                ("p", "2.5. Исполнитель самостоятельно уплачивает налоги с дохода и передаёт Заказчику чек «Мой налог» "
                      "(для самозанятых). Договор не является трудовым."),
                ("p", f"2.6. Договор подписан простыми электронными подписями сторон (раздел 7 оферты). "
                      f"Оператор сервиса: {c['operator']} — не является стороной договора."),
                ("h", "3. Реквизиты сторон"),
                ("kv", self._employer_kv(e)),
                ("kv", self._worker_kv(w)),
            ]
            if doc.status == "cancelled":
                blocks.append(("total", "Договор прекращён: запись на смену отменена."))
            return PdfSpec(title=f"Договор оказания услуг № {doc.number}",
                           subtitle=f"{s['city']}, {_date(datetime.fromisoformat(c['date']))}", blocks=blocks,
                           signatures=[self._signature_block(doc, "employer", f"Заказчик: {e['short_name']}"),
                                       self._signature_block(doc, "worker", f"Исполнитель: {w['name']}")],
                           footer=footer, created=created, keywords=doc.content_hash)
        # акт
        basis = f"по договору оказания услуг № {c['contract']}" if c.get("contract") else \
            "на условиях оферты сервиса «НаСмену»"
        accepted = {"confirm": "Заказчик подтвердил оказание услуг в сервисе.",
                    "auto": f"Заказчик не заявил возражений в течение {self.settings.auto_confirm_after_h} ч после "
                            "окончания смены — услуги считаются принятыми (раздел 5 оферты).",
                    "dispute": "Объём оплаты определён решением поддержки НаСмену по спору (раздел 5 оферты)."}
        blocks = [
            ("p", f"{w['name']} (Исполнитель) оказал(а), а {e['name']} (Заказчик) принял(а) услуги {basis}."),
            ("table", (("№", "Услуга", "Дата и время", "Сумма"),
                       [("1", f"{s['category']}: смена № {s['id']} «{s['title']}», {s['city']}, {s['address']}", when,
                         money(c["amount"]))], (10, 92, 38, 34))),
            ("total", f"Итого: {money(c['amount'])}, НДС не облагается."),
            ("p", f"Сумма прописью: {rubles_in_words(c['amount'])}."),
            ("kv", [("Отметка прихода", _dt(c.get("checkin_at"))), ("Отметка ухода", _dt(c.get("checkout_at")))]),
            ("p", accepted.get(c.get("accepted_by"), "") + " Стороны претензий по объёму, качеству и срокам "
                  "оказания услуг не имеют, кроме заявленных в споре."),
            ("h", "Реквизиты сторон"),
            ("kv", self._employer_kv(e)),
            ("kv", self._worker_kv(w)),
        ]
        return PdfSpec(title=f"Акт об оказании услуг № {doc.number}",
                       subtitle=f"{s['city']}, {_date(datetime.fromisoformat(c['date']))}", blocks=blocks,
                       signatures=[self._signature_block(doc, "employer", f"Заказчик: {e['short_name']}"),
                                   self._signature_block(doc, "worker", f"Исполнитель: {w['name']}")],
                       footer=footer, created=created, keywords=doc.content_hash)
