"""Поддержка: обращения пользователей из приложений и ответы администраторов.

Новое обращение и каждое сообщение пользователя уходят администраторам в Telegram; ответить можно
в админ-панели приложения или ответом (reply) на это сообщение в боте. Ответ приходит пользователю
пушем и в Telegram, в приложении — в разделе «Поддержка»."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ..clock import Clock
from ..config import Settings
from ..db import Database
from .errors import ConflictError, DomainError, NotFoundError

TOPICS = {
    "payment": "Оплата и выплаты",
    "shift": "Смена и запись",
    "documents": "Документы",
    "account": "Аккаунт и вход",
    "other": "Другое",
}
STATUSES = ("open", "answered", "closed")
STATUS_TITLES = {"open": "Ждёт ответа", "answered": "Есть ответ", "closed": "Закрыто"}
MESSAGE_MIN = 10
MESSAGE_MAX = 2000
SUBJECT_MAX = 120
MAX_OPEN_PER_USER = 5


class SupportInvalid(DomainError):
    code = "validation_failed"

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class SupportMessage:
    id: int
    author: str          # user | support
    author_id: int
    body: str
    channel: str
    created_at: datetime


@dataclass(frozen=True)
class Ticket:
    id: int
    user_id: int
    topic: str
    subject: str
    status: str
    booking_id: int | None
    user_unread: bool
    created_at: datetime
    updated_at: datetime
    messages: tuple[SupportMessage, ...] = ()
    last_message: SupportMessage | None = None

    @property
    def topic_title(self) -> str:
        return TOPICS.get(self.topic, TOPICS["other"])

    @property
    def status_title(self) -> str:
        return STATUS_TITLES[self.status]


class SupportService:
    def __init__(self, db: Database, clock: Clock, settings: Settings) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings

    # --- Пользователь ---

    async def create(self, user_id: int, *, topic: str, message: str, subject: str = "",
                     booking_id: int | None = None, channel: str = "app") -> Ticket:
        topic = topic if topic in TOPICS else "other"
        body = self._body(message)
        subject = " ".join((subject or "").split())[:SUBJECT_MAX] or _subject_from(body, topic)
        opened = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM support_tickets WHERE user_id = ? AND status != 'closed'", (user_id,))
        if opened["n"] >= MAX_OPEN_PER_USER:
            raise ConflictError("Уже открыто 5 обращений — дождитесь ответа или закройте решённые.")
        now = self.clock.now().isoformat()
        ticket_id = await self.db.execute(
            """INSERT INTO support_tickets (user_id, topic, subject, status, booking_id, user_unread, created_at, updated_at)
               VALUES (?, ?, ?, 'open', ?, 0, ?, ?)""", (user_id, topic, subject, booking_id, now, now))
        await self._add(ticket_id, "user", user_id, body, channel, now)
        return await self._load(ticket_id)

    async def list_for(self, user_id: int, *, offset: int = 0, limit: int = 50) -> list[Ticket]:
        rows = await self.db.fetchall(
            "SELECT * FROM support_tickets WHERE user_id = ? ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
            (user_id, limit, offset))
        return [await self._with_last(r) for r in rows]

    async def unread_count(self, user_id: int) -> int:
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM support_tickets WHERE user_id = ? AND user_unread = 1", (user_id,))
        return row["n"]

    async def get_for(self, user_id: int, ticket_id: int, *, mark_read: bool = True) -> Ticket:
        ticket = await self._load(ticket_id)
        if ticket is None or ticket.user_id != user_id:
            raise NotFoundError("Обращение не найдено.")
        if mark_read and ticket.user_unread:
            await self.db.execute("UPDATE support_tickets SET user_unread = 0 WHERE id = ?", (ticket_id,))
            ticket = await self._load(ticket_id)
        return ticket

    async def reply_as_user(self, user_id: int, ticket_id: int, message: str, channel: str = "app") -> Ticket:
        await self.get_for(user_id, ticket_id, mark_read=False)
        body = self._body(message)
        now = self.clock.now().isoformat()
        await self._add(ticket_id, "user", user_id, body, channel, now)
        # Новое сообщение снова ждёт ответа, даже если обращение было закрыто.
        await self.db.execute("UPDATE support_tickets SET status = 'open', user_unread = 0, updated_at = ? WHERE id = ?",
                              (now, ticket_id))
        return await self._load(ticket_id)

    async def close_by_user(self, user_id: int, ticket_id: int) -> Ticket:
        await self.get_for(user_id, ticket_id, mark_read=False)
        return await self._close(ticket_id)

    # --- Администратор ---

    async def admin_list(self, status: str | None = None, *, limit: int = 100) -> list[Ticket]:
        if status in STATUSES:
            rows = await self.db.fetchall(
                "SELECT * FROM support_tickets WHERE status = ? ORDER BY updated_at DESC, id DESC LIMIT ?", (status, limit))
        else:
            rows = await self.db.fetchall(
                "SELECT * FROM support_tickets ORDER BY updated_at DESC, id DESC LIMIT ?", (limit,))
        return [await self._with_last(r) for r in rows]

    async def open_count(self) -> int:
        row = await self.db.fetchone("SELECT COUNT(*) AS n FROM support_tickets WHERE status = 'open'")
        return row["n"]

    async def admin_get(self, ticket_id: int) -> Ticket:
        ticket = await self._load(ticket_id)
        if ticket is None:
            raise NotFoundError("Обращение не найдено.")
        return ticket

    async def reply_as_support(self, admin_id: int, ticket_id: int, message: str, channel: str = "app") -> Ticket:
        ticket = await self.admin_get(ticket_id)
        body = self._body(message, minimum=2)
        now = self.clock.now().isoformat()
        await self._add(ticket.id, "support", admin_id, body, channel, now)
        await self.db.execute(
            "UPDATE support_tickets SET status = 'answered', user_unread = 1, updated_at = ? WHERE id = ?",
            (now, ticket.id))
        return await self._load(ticket.id)

    async def close_by_support(self, ticket_id: int) -> Ticket:
        await self.admin_get(ticket_id)
        return await self._close(ticket_id)

    # --- Внутреннее ---

    async def _close(self, ticket_id: int) -> Ticket:
        await self.db.execute("UPDATE support_tickets SET status = 'closed', updated_at = ? WHERE id = ?",
                              (self.clock.now().isoformat(), ticket_id))
        return await self._load(ticket_id)

    @staticmethod
    def _body(message: str, minimum: int = MESSAGE_MIN) -> str:
        body = (message or "").strip()
        if len(body) < minimum:
            raise SupportInvalid("message", f"Опишите вопрос подробнее — от {minimum} символов.")
        if len(body) > MESSAGE_MAX:
            raise SupportInvalid("message", f"Не длиннее {MESSAGE_MAX} символов.")
        return body

    async def _add(self, ticket_id: int, author: str, author_id: int, body: str, channel: str, now: str) -> None:
        await self.db.execute(
            "INSERT INTO support_messages (ticket_id, author, author_id, body, channel, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (ticket_id, author, author_id, body, channel, now))

    async def _messages(self, ticket_id: int) -> tuple[SupportMessage, ...]:
        rows = await self.db.fetchall("SELECT * FROM support_messages WHERE ticket_id = ? ORDER BY id", (ticket_id,))
        return tuple(_message(r) for r in rows)

    async def _load(self, ticket_id: int) -> Ticket | None:
        row = await self.db.fetchone("SELECT * FROM support_tickets WHERE id = ?", (ticket_id,))
        if row is None:
            return None
        messages = await self._messages(ticket_id)
        return _ticket(row, messages=messages, last=messages[-1] if messages else None)

    async def _with_last(self, row) -> Ticket:
        last = await self.db.fetchone(
            "SELECT * FROM support_messages WHERE ticket_id = ? ORDER BY id DESC LIMIT 1", (row["id"],))
        return _ticket(row, last=_message(last) if last else None)


def _subject_from(body: str, topic: str) -> str:
    first = " ".join(body.split())
    return first if len(first) <= 60 else first[:59].rstrip() + "…"


def _message(row) -> SupportMessage:
    return SupportMessage(id=row["id"], author=row["author"], author_id=row["author_id"], body=row["body"],
                          channel=row["channel"], created_at=datetime.fromisoformat(row["created_at"]))


def _ticket(row, *, messages: tuple[SupportMessage, ...] = (), last: SupportMessage | None = None) -> Ticket:
    return Ticket(id=row["id"], user_id=row["user_id"], topic=row["topic"], subject=row["subject"],
                  status=row["status"], booking_id=row["booking_id"], user_unread=bool(row["user_unread"]),
                  created_at=datetime.fromisoformat(row["created_at"]),
                  updated_at=datetime.fromisoformat(row["updated_at"]), messages=messages, last_message=last)
