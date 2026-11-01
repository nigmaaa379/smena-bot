"""Вход в iOS-приложение через Telegram-бота и сессии приложения.

1. Приложение создаёт вход: получает публичный `id` и секрет опроса `secret`.
2. Пользователь открывает deep-link `t.me/<бот>?start=login_<id>` и подтверждает вход кнопкой.
3. Приложение опрашивает вход своим секретом и получает токен сессии.

Личность пользователя — его Telegram ID, поэтому уведомления о сменах приходят в бот,
а аккаунт общий для бота и приложения. В базе хранятся только SHA-256 секретов и токенов."""
from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..clock import Clock
from ..config import Settings
from ..db import Database
from .errors import ConflictError, DomainError, NotFoundError

LOGIN_ID_BYTES = 18      # 24 символа base64url — влезает в deep-link Telegram (до 64)
SECRET_BYTES = 32
TOKEN_BYTES = 32
TOUCH_EVERY = timedelta(hours=1)  # last_used_at обновляем не чаще раза в час
PURGE_AFTER = timedelta(days=1)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class LoginPending(DomainError):
    code = "login_pending"


class LoginDenied(DomainError):
    code = "login_denied"


class LoginExpired(DomainError):
    code = "login_expired"


@dataclass(frozen=True)
class LoginStart:
    id: str
    secret: str
    expires_at: datetime


@dataclass(frozen=True)
class SessionToken:
    token: str
    telegram_id: int
    expires_at: datetime


@dataclass(frozen=True)
class Principal:
    telegram_id: int
    session_id: int


class AppAuthService:
    def __init__(self, db: Database, clock: Clock, settings: Settings) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings

    # --- вход через бота -------------------------------------------------------------
    async def start_login(self) -> LoginStart:
        now = self.clock.now()
        await self.db.execute("DELETE FROM app_logins WHERE expires_at < ?", ((now - PURGE_AFTER).isoformat(),))
        login = LoginStart(id=secrets.token_urlsafe(LOGIN_ID_BYTES), secret=secrets.token_urlsafe(SECRET_BYTES),
                           expires_at=now + timedelta(seconds=self.settings.login_ttl_s))
        await self.db.execute(
            "INSERT INTO app_logins (id, secret_hash, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (login.id, digest(login.secret), now.isoformat(), login.expires_at.isoformat()),
        )
        return login

    async def is_pending(self, login_id: str) -> bool:
        row = await self.db.fetchone(
            "SELECT 1 FROM app_logins WHERE id = ? AND status = 'pending' AND expires_at > ?",
            (login_id, self.clock.now().isoformat()),
        )
        return row is not None

    async def approve(self, login_id: str, telegram_id: int) -> bool:
        return await self._decide(login_id, "approved", telegram_id)

    async def deny(self, login_id: str, telegram_id: int) -> bool:
        return await self._decide(login_id, "denied", telegram_id)

    async def _decide(self, login_id: str, status: str, telegram_id: int) -> bool:
        changed = await self.db.execute_rowcount(
            """UPDATE app_logins SET status = ?, telegram_id = ?
               WHERE id = ? AND status = 'pending' AND expires_at > ?""",
            (status, telegram_id, login_id, self.clock.now().isoformat()),
        )
        return changed == 1

    async def exchange(self, login_id: str, secret: str) -> SessionToken:
        """Обмен подтверждённого входа на сессию. Ровно один раз."""
        row = await self.db.fetchone("SELECT * FROM app_logins WHERE id = ?", (login_id,))
        # Неизвестный id и неверный секрет неотличимы — нельзя перебирать чужие входы.
        if row is None or not hmac.compare_digest(row["secret_hash"], digest(secret)):
            raise NotFoundError("Вход не найден. Начните заново.")
        if row["status"] == "denied":
            raise LoginDenied("Вход отклонён в Telegram.")
        if row["status"] == "consumed":
            raise ConflictError("Этот вход уже использован. Начните заново.")
        if row["status"] == "pending":
            if datetime.fromisoformat(row["expires_at"]) <= self.clock.now():
                raise LoginExpired("Время на подтверждение истекло. Начните вход заново.")
            raise LoginPending("Ждём подтверждения в Telegram.")
        consumed = await self.db.execute_rowcount(
            "UPDATE app_logins SET status = 'consumed' WHERE id = ? AND status = 'approved'", (login_id,)
        )
        if consumed != 1:
            raise ConflictError("Этот вход уже использован. Начните заново.")
        return await self.create_session(row["telegram_id"])

    # --- сессии -----------------------------------------------------------------------
    async def create_session(self, telegram_id: int) -> SessionToken:
        now = self.clock.now()
        token = secrets.token_urlsafe(TOKEN_BYTES)
        expires_at = now + timedelta(days=self.settings.session_ttl_days)
        await self.db.execute(
            """INSERT INTO app_sessions (token_hash, telegram_id, created_at, expires_at, last_used_at)
               VALUES (?, ?, ?, ?, ?)""",
            (digest(token), telegram_id, now.isoformat(), expires_at.isoformat(), now.isoformat()),
        )
        return SessionToken(token, telegram_id, expires_at)

    async def resolve(self, token: str) -> Principal | None:
        if not token or len(token) > 128:
            return None
        now = self.clock.now()
        row = await self.db.fetchone(
            "SELECT * FROM app_sessions WHERE token_hash = ? AND revoked = 0 AND expires_at > ?",
            (digest(token), now.isoformat()),
        )
        if row is None:
            return None
        if datetime.fromisoformat(row["last_used_at"]) <= now - TOUCH_EVERY:
            await self.db.execute("UPDATE app_sessions SET last_used_at = ? WHERE id = ?", (now.isoformat(), row["id"]))
        return Principal(row["telegram_id"], row["id"])

    async def revoke(self, session_id: int) -> None:
        await self.db.execute("UPDATE app_sessions SET revoked = 1 WHERE id = ?", (session_id,))

    async def revoke_all(self, telegram_id: int) -> int:
        return await self.db.execute_rowcount(
            "UPDATE app_sessions SET revoked = 1 WHERE telegram_id = ? AND revoked = 0", (telegram_id,)
        )
