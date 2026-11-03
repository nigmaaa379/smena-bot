"""Вход в приложения и сессии.

Способы входа:
* Telegram — приложение создаёт вход, пользователь подтверждает его кнопкой в боте
  (deep-link `t.me/<бот>?start=login_<id>`), приложение опрашивает вход своим секретом;
* Яндекс ID и VK ID — тот же объект входа, но подтверждает его провайдер: после callback сервер
  перенаправляет в приложение с одноразовым кодом завершения, без которого секрет бесполезен
  (защита от подмены входа — login CSRF);
* код из письма или SMS и Sign in with Apple — см. otp.py и apple.py.

Сессия — пара токенов: короткий access (Authorization: Bearer) и refresh с ротацией.
Повторное использование старого refresh-токена (кража) закрывает сессию. В базе — только SHA-256."""
from __future__ import annotations

import hashlib
import hmac
import json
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
REFRESH_GRACE = timedelta(seconds=30)  # повтор обновления (потерян ответ) не считаем кражей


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
    pkce_verifier: str | None = None


@dataclass(frozen=True)
class SessionToken:
    token: str
    user_id: int
    expires_at: datetime
    refresh_token: str = ""
    refresh_expires_at: datetime | None = None
    method: str = "telegram"


@dataclass(frozen=True)
class Principal:
    user_id: int
    session_id: int
    method: str = "telegram"


@dataclass(frozen=True)
class ExchangeResult:
    provider: str
    session: SessionToken | None = None  # вход
    linked: object | None = None         # привязка способа к уже вошедшему аккаунту (Identity)


class AppAuthService:
    def __init__(self, db: Database, clock: Clock, settings: Settings, accounts) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings
        self.accounts = accounts

    # --- вход через бота или OAuth-провайдера ----------------------------------------
    async def start_login(self, provider: str = "telegram", *, link_user_id: int | None = None) -> LoginStart:
        now = self.clock.now()
        await self.db.execute("DELETE FROM app_logins WHERE expires_at < ?", ((now - PURGE_AFTER).isoformat(),))
        verifier = secrets.token_urlsafe(48) if provider != "telegram" else None
        login = LoginStart(id=secrets.token_urlsafe(LOGIN_ID_BYTES), secret=secrets.token_urlsafe(SECRET_BYTES),
                           expires_at=now + timedelta(seconds=self.settings.login_ttl_s), pkce_verifier=verifier)
        await self.db.execute(
            """INSERT INTO app_logins (id, secret_hash, created_at, expires_at, provider, link_user_id, pkce_verifier)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (login.id, digest(login.secret), now.isoformat(), login.expires_at.isoformat(), provider,
             link_user_id, verifier),
        )
        return login

    async def is_pending(self, login_id: str, provider: str = "telegram") -> bool:
        row = await self.db.fetchone(
            "SELECT 1 FROM app_logins WHERE id = ? AND provider = ? AND status = 'pending' AND expires_at > ?",
            (login_id, provider, self.clock.now().isoformat()),
        )
        return row is not None

    async def pending_oauth(self, login_id: str, provider: str) -> str | None:
        """PKCE verifier незавершённого OAuth-входа (None — вход не найден или устарел)."""
        row = await self.db.fetchone(
            """SELECT pkce_verifier FROM app_logins
               WHERE id = ? AND provider = ? AND status = 'pending' AND expires_at > ?""",
            (login_id, provider, self.clock.now().isoformat()),
        )
        return row["pkce_verifier"] if row else None

    async def approve(self, login_id: str, telegram_id: int, display: str = "") -> bool:
        return await self._decide(login_id, "approved", telegram_id, display)

    async def deny(self, login_id: str, telegram_id: int) -> bool:
        return await self._decide(login_id, "denied", telegram_id, "")

    async def _decide(self, login_id: str, status: str, telegram_id: int, display: str) -> bool:
        changed = await self.db.execute_rowcount(
            """UPDATE app_logins SET status = ?, telegram_id = ?, subject = ?, display = ?
               WHERE id = ? AND provider = 'telegram' AND status = 'pending' AND expires_at > ?""",
            (status, telegram_id, str(telegram_id), display[:120], login_id, self.clock.now().isoformat()),
        )
        return changed == 1

    async def complete_oauth(self, login_id: str, provider: str, subject: str, display: str,
                             profile: dict | None) -> str | None:
        """Провайдер подтвердил пользователя. Возвращает код завершения для приложения."""
        completion = secrets.token_urlsafe(24)
        changed = await self.db.execute_rowcount(
            """UPDATE app_logins SET status = 'approved', subject = ?, display = ?, profile = ?, completion_hash = ?
               WHERE id = ? AND provider = ? AND status = 'pending' AND expires_at > ?""",
            (subject, display[:120], json.dumps(profile or {}, ensure_ascii=False), digest(completion),
             login_id, provider, self.clock.now().isoformat()),
        )
        return completion if changed == 1 else None

    async def fail_oauth(self, login_id: str, provider: str) -> None:
        await self.db.execute(
            "UPDATE app_logins SET status = 'denied' WHERE id = ? AND provider = ? AND status = 'pending'",
            (login_id, provider),
        )

    async def exchange(self, login_id: str, secret: str, completion: str = "") -> ExchangeResult:
        """Обмен подтверждённого входа на сессию (или привязку способа входа). Ровно один раз."""
        row = await self.db.fetchone("SELECT * FROM app_logins WHERE id = ?", (login_id,))
        # Неизвестный id и неверный секрет неотличимы — нельзя перебирать чужие входы.
        if row is None or not hmac.compare_digest(row["secret_hash"], digest(secret)):
            raise NotFoundError("Вход не найден. Начните заново.")
        provider = row["provider"]
        if row["status"] == "denied":
            raise LoginDenied("Вход отклонён в Telegram." if provider == "telegram" else "Вход отменён.")
        if row["status"] == "consumed":
            raise ConflictError("Этот вход уже использован. Начните заново.")
        if row["status"] == "pending":
            if datetime.fromisoformat(row["expires_at"]) <= self.clock.now():
                raise LoginExpired("Время на подтверждение истекло. Начните вход заново.")
            raise LoginPending("Ждём подтверждения в Telegram." if provider == "telegram"
                               else "Завершите вход в открывшемся окне.")
        if provider != "telegram":
            # Код завершения пришёл только на устройство, где пользователь прошёл вход у провайдера.
            if not completion or not row["completion_hash"] or not hmac.compare_digest(
                    row["completion_hash"], digest(completion)):
                raise NotFoundError("Вход не найден. Начните заново.")
        consumed = await self.db.execute_rowcount(
            "UPDATE app_logins SET status = 'consumed' WHERE id = ? AND status = 'approved'", (login_id,)
        )
        if consumed != 1:
            raise ConflictError("Этот вход уже использован. Начните заново.")
        subject = row["subject"] or str(row["telegram_id"])
        profile = json.loads(row["profile"]) if row["profile"] else None
        if row["link_user_id"] is not None:
            identity = await self.accounts.link(row["link_user_id"], provider, subject,
                                                display=row["display"], profile=profile)
            return ExchangeResult(provider, linked=identity)
        user_id = await self.accounts.sign_in(provider, subject, display=row["display"], profile=profile)
        return ExchangeResult(provider, session=await self.create_session(user_id, provider))

    # --- сессии -----------------------------------------------------------------------
    async def create_session(self, user_id: int, method: str = "telegram") -> SessionToken:
        now = self.clock.now()
        access, refresh = secrets.token_urlsafe(TOKEN_BYTES), secrets.token_urlsafe(TOKEN_BYTES)
        expires_at = now + timedelta(minutes=self.settings.access_ttl_min)
        refresh_expires_at = now + timedelta(days=self.settings.session_ttl_days)
        await self.db.execute(
            """INSERT INTO app_sessions (token_hash, user_id, created_at, expires_at, last_used_at, method,
                                         refresh_hash, refreshed_at, refresh_expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (digest(access), user_id, now.isoformat(), expires_at.isoformat(), now.isoformat(), method,
             digest(refresh), now.isoformat(), refresh_expires_at.isoformat()),
        )
        return SessionToken(access, user_id, expires_at, refresh, refresh_expires_at, method)

    async def refresh(self, refresh_token: str) -> SessionToken | None:
        """Ротация: новый access и refresh, старый refresh перестаёт действовать."""
        if not refresh_token or len(refresh_token) > 128:
            return None
        now = self.clock.now()
        old = digest(refresh_token)
        row = await self.db.fetchone(
            "SELECT * FROM app_sessions WHERE refresh_hash = ? AND revoked = 0 AND refresh_expires_at > ?",
            (old, now.isoformat()),
        )
        if row is None:
            reused = await self.db.fetchone(
                "SELECT * FROM app_sessions WHERE prev_refresh_hash = ? AND revoked = 0", (old,)
            )
            if reused is None:
                return None
            if datetime.fromisoformat(reused["refreshed_at"]) < now - REFRESH_GRACE:
                await self.revoke(reused["id"])  # старый refresh всплыл позже — вероятна кража
                return None
            row, old = reused, reused["refresh_hash"]
        access, refresh = secrets.token_urlsafe(TOKEN_BYTES), secrets.token_urlsafe(TOKEN_BYTES)
        expires_at = now + timedelta(minutes=self.settings.access_ttl_min)
        refresh_expires_at = now + timedelta(days=self.settings.session_ttl_days)
        changed = await self.db.execute_rowcount(
            """UPDATE app_sessions SET token_hash = ?, expires_at = ?, refresh_hash = ?, prev_refresh_hash = ?,
                      refreshed_at = ?, refresh_expires_at = ?, last_used_at = ?
               WHERE id = ? AND refresh_hash = ? AND revoked = 0""",
            (digest(access), expires_at.isoformat(), digest(refresh), digest(refresh_token), now.isoformat(),
             refresh_expires_at.isoformat(), now.isoformat(), row["id"], old),
        )
        if changed != 1:
            return None
        return SessionToken(access, row["user_id"], expires_at, refresh, refresh_expires_at, row["method"])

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
        return Principal(row["user_id"], row["id"], row["method"])

    async def revoke(self, session_id: int) -> None:
        await self.db.execute("UPDATE app_sessions SET revoked = 1 WHERE id = ?", (session_id,))

    async def revoke_all(self, user_id: int) -> int:
        return await self.db.execute_rowcount(
            "UPDATE app_sessions SET revoked = 1 WHERE user_id = ? AND revoked = 0", (user_id,)
        )
