"""Одноразовые коды для входа и привязки почты или телефона.

Код — 6 цифр, хранится только SHA-256 (с id запроса). Не больше N неверных попыток, повторная
отправка — не чаще раза в минуту и не больше N раз в час на адрес: SMS стоят денег, а перебор
кода должен упираться в лимиты задолго до успеха."""
from __future__ import annotations

import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..clock import Clock
from ..config import Settings
from ..db import Database
from .auth import digest
from .errors import DomainError, NotFoundError
from .senders import Sender, mask
from .validation import normalize_phone

CODE_LENGTH = 6
CHANNELS = ("email", "phone")
_EMAIL = re.compile(r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,190}\.[A-Za-z]{2,24}$")


class OtpThrottled(DomainError):
    code = "otp_throttled"

    def __init__(self, message: str, retry_after_s: int) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class OtpInvalid(DomainError):
    code = "otp_invalid"


class OtpExpired(DomainError):
    code = "otp_expired"


class ChannelUnavailable(DomainError):
    code = "method_unavailable"


@dataclass(frozen=True)
class OtpStart:
    id: str
    channel: str
    destination: str
    masked: str
    expires_at: datetime
    resend_after_s: int


@dataclass(frozen=True)
class OtpResult:
    channel: str
    destination: str
    link_user_id: int | None


def normalize_email(raw: str) -> str:
    email = raw.strip().lower()
    if len(email) > 254 or not _EMAIL.match(email) or ".." in email:
        raise DomainError("Проверьте адрес почты, например name@yandex.ru.")
    return email


def normalize_destination(channel: str, raw: str) -> str:
    if channel == "email":
        return normalize_email(raw)
    if channel == "phone":
        return normalize_phone(raw)
    raise DomainError("Код можно получить на почту или по SMS.")


class OtpService:
    def __init__(self, db: Database, clock: Clock, settings: Settings,
                 senders: dict[str, Sender | None]) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings
        self.senders = senders

    def available(self, channel: str) -> bool:
        return self.senders.get(channel) is not None

    async def start(self, channel: str, raw_destination: str, *, link_user_id: int | None = None) -> OtpStart:
        sender = self.senders.get(channel)
        if sender is None:
            raise ChannelUnavailable("Этот способ входа сейчас недоступен.")
        destination = normalize_destination(channel, raw_destination)
        now = self.clock.now()
        await self.db.execute("DELETE FROM otp_challenges WHERE expires_at < ?", ((now - timedelta(days=1)).isoformat(),))
        await self._throttle(destination, now)
        await self._budget(channel, now)
        code = self.settings.dev_fixed_code or "".join(str(secrets.randbelow(10)) for _ in range(CODE_LENGTH))
        challenge_id = secrets.token_urlsafe(18)
        expires_at = now + timedelta(seconds=self.settings.otp_ttl_s)
        await self.db.execute(
            """INSERT INTO otp_challenges (id, channel, destination, code_hash, link_user_id, created_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (challenge_id, channel, destination, digest(f"{challenge_id}:{code}"), link_user_id,
             now.isoformat(), expires_at.isoformat()),
        )
        try:
            await sender.send_code(destination, code)
        except DomainError:
            # Неотправленный код не должен съедать лимит повторной отправки.
            await self.db.execute("DELETE FROM otp_challenges WHERE id = ?", (challenge_id,))
            raise
        return OtpStart(challenge_id, channel, destination, mask(destination), expires_at, self.settings.otp_resend_s)

    async def _throttle(self, destination: str, now: datetime) -> None:
        rows = await self.db.fetchall(
            "SELECT created_at FROM otp_challenges WHERE destination = ? AND created_at > ? ORDER BY created_at DESC",
            (destination, (now - timedelta(hours=1)).isoformat()),
        )
        if rows:
            since_last = (now - datetime.fromisoformat(rows[0]["created_at"])).total_seconds()
            if since_last < self.settings.otp_resend_s:
                wait = int(self.settings.otp_resend_s - since_last) + 1
                raise OtpThrottled(f"Новый код можно запросить через {wait} с.", wait)
        if len(rows) >= self.settings.otp_max_per_hour:
            oldest = datetime.fromisoformat(rows[-1]["created_at"])
            wait = int((oldest + timedelta(hours=1) - now).total_seconds()) + 1
            raise OtpThrottled("Слишком много кодов. Попробуйте позже или войдите другим способом.", wait)

    async def _budget(self, channel: str, now: datetime) -> None:
        """Защита от SMS-накрутки: при всплеске кодов канал временно закрывается, вход другими способами работает."""
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM otp_challenges WHERE channel = ? AND created_at > ?",
            (channel, (now - timedelta(days=1)).isoformat()),
        )
        if row["n"] >= self.settings.otp_daily_limit:
            raise ChannelUnavailable("Вход по коду временно недоступен. Войдите другим способом.")

    async def verify(self, challenge_id: str, code: str) -> OtpResult:
        row = await self.db.fetchone("SELECT * FROM otp_challenges WHERE id = ?", (challenge_id,))
        if row is None:
            raise NotFoundError("Код не найден. Запросите новый.")
        if row["status"] != "pending":
            raise OtpExpired("Код уже использован или сгорел. Запросите новый.")
        if datetime.fromisoformat(row["expires_at"]) <= self.clock.now():
            raise OtpExpired("Срок действия кода истёк. Запросите новый.")
        code = re.sub(r"\s", "", code)
        if not hmac.compare_digest(row["code_hash"], digest(f"{challenge_id}:{code}")):
            # Счётчик и сгорание — одним UPDATE, чтобы параллельные попытки не обошли лимит.
            await self.db.execute(
                """UPDATE otp_challenges SET attempts = attempts + 1,
                          status = CASE WHEN attempts + 1 >= ? THEN 'failed' ELSE status END
                   WHERE id = ? AND status = 'pending'""",
                (self.settings.otp_max_attempts, challenge_id),
            )
            left = self.settings.otp_max_attempts - row["attempts"] - 1
            if left <= 0:
                raise OtpExpired("Слишком много неверных попыток. Запросите новый код.")
            raise OtpInvalid(f"Неверный код. Осталось попыток: {left}.")
        consumed = await self.db.execute_rowcount(
            "UPDATE otp_challenges SET status = 'consumed' WHERE id = ? AND status = 'pending' AND attempts < ?",
            (challenge_id, self.settings.otp_max_attempts),
        )
        if consumed != 1:
            raise OtpExpired("Код уже использован. Запросите новый.")
        return OtpResult(row["channel"], row["destination"], row["link_user_id"])
