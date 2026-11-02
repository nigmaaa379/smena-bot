"""Аккаунты и способы входа.

Аккаунт — это `users.id`. Исторически он равен Telegram ID; аккаунты, созданные по почте, SMS,
Яндекс ID, VK ID или Apple, получают id из таблицы `accounts` начиная с 2^52 — за пределами
пространства Telegram ID (не больше 52 значащих бит), поэтому они никогда не пересекутся.
Способ входа (identity) — пара «провайдер + идентификатор у провайдера», уникальная во всей базе."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..clock import Clock
from ..db import Database
from .errors import ConflictError, DomainError, NotFoundError

ACCOUNT_ID_BASE = 1 << 52
PROVIDERS = ("telegram", "email", "phone", "yandex", "vk", "apple")
PROVIDER_TITLES = {
    "telegram": "Telegram", "email": "Почта", "phone": "Телефон",
    "yandex": "Яндекс ID", "vk": "VK ID", "apple": "Apple ID",
}
PREFILL_KEYS = ("full_name", "email", "phone", "birth_date")


@dataclass(frozen=True)
class Identity:
    id: int
    user_id: int
    provider: str
    subject: str
    display: str
    created_at: datetime
    last_login_at: datetime | None
    profile: dict[str, str] | None = None

    @classmethod
    def from_row(cls, row) -> "Identity":
        return cls(
            id=row["id"], user_id=row["user_id"], provider=row["provider"], subject=row["subject"],
            display=row["display"], created_at=datetime.fromisoformat(row["created_at"]),
            last_login_at=datetime.fromisoformat(row["last_login_at"]) if row["last_login_at"] else None,
            profile=_profile(row["profile"]),
        )


def _profile(raw: str | None) -> dict[str, str] | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return {k: str(v) for k, v in data.items() if k in PREFILL_KEYS and v} if isinstance(data, dict) else None


def dump_profile(profile: dict[str, Any] | None) -> str | None:
    clean = {k: str(v).strip()[:120] for k, v in (profile or {}).items() if k in PREFILL_KEYS and v}
    return json.dumps(clean, ensure_ascii=False) if clean else None


def is_telegram_born(user_id: int) -> bool:
    return 0 < user_id < ACCOUNT_ID_BASE


class AccountService:
    def __init__(self, db: Database, clock: Clock) -> None:
        self.db = db
        self.clock = clock

    async def find(self, provider: str, subject: str) -> Identity | None:
        row = await self.db.fetchone("SELECT * FROM identities WHERE provider = ? AND subject = ?", (provider, subject))
        return Identity.from_row(row) if row else None

    async def for_user(self, user_id: int) -> list[Identity]:
        rows = await self.db.fetchall("SELECT * FROM identities WHERE user_id = ? ORDER BY id", (user_id,))
        return [Identity.from_row(r) for r in rows]

    async def telegram_account(self, telegram_id: int) -> int | None:
        """Аккаунт, к которому привязан этот Telegram (None — Telegram ещё не входил)."""
        found = await self.find("telegram", str(telegram_id))
        return found.user_id if found else None

    async def telegram_chat(self, user_id: int) -> int | None:
        """Куда писать пользователю в Telegram: привязанный Telegram или сам id для старых аккаунтов."""
        row = await self.db.fetchone(
            "SELECT subject FROM identities WHERE user_id = ? AND provider = 'telegram' ORDER BY id LIMIT 1",
            (user_id,),
        )
        if row is not None:
            return int(row["subject"])
        return user_id if is_telegram_born(user_id) else None

    async def prefill(self, user_id: int) -> dict[str, str]:
        """Данные от провайдеров входа для автозаполнения анкеты (свежие — поверх старых)."""
        merged: dict[str, str] = {}
        for identity in await self.for_user(user_id):
            if identity.provider in ("email", "phone"):
                merged.setdefault(identity.provider, identity.subject)
            for key, value in (identity.profile or {}).items():
                merged.setdefault(key, value)
        return merged

    async def sign_in(self, provider: str, subject: str, *, display: str = "",
                      profile: dict[str, Any] | None = None) -> int:
        """Вход: известный способ → его аккаунт; новый → новый аккаунт. Возвращает id аккаунта."""
        _check_provider(provider)
        now = self.clock.now().isoformat()
        found = await self.find(provider, subject)
        if found is not None:
            await self.db.execute(
                """UPDATE identities SET last_login_at = ?, display = CASE WHEN ? != '' THEN ? ELSE display END,
                          profile = COALESCE(?, profile) WHERE id = ?""",
                (now, display, display, dump_profile(profile), found.id),
            )
            return found.user_id
        user_id = int(subject) if provider == "telegram" else await self._new_account_id()
        try:
            await self._insert(user_id, provider, subject, display, profile, last_login=now)
        except sqlite3.IntegrityError:  # параллельный первый вход тем же способом
            found = await self.find(provider, subject)
            if found is None:
                raise
            return found.user_id
        return user_id

    async def link(self, user_id: int, provider: str, subject: str, *, display: str = "",
                   profile: dict[str, Any] | None = None) -> Identity:
        """Привязать ещё один способ входа к аккаунту. Чужой способ входа не перехватывается."""
        _check_provider(provider)
        found = await self.find(provider, subject)
        if found is not None:
            if found.user_id != user_id:
                raise ConflictError(f"{PROVIDER_TITLES[provider]} уже привязан к другому аккаунту. "
                                    "Войдите им и удалите тот аккаунт или выберите другой способ.")
            return found
        if provider == "telegram":
            taken = await self.db.fetchone("SELECT 1 FROM users WHERE id = ? AND deleted = 0", (int(subject),))
            if taken is not None and int(subject) != user_id:
                raise ConflictError("Этот Telegram уже зарегистрирован в боте как отдельный аккаунт.")
        if any(i.provider == provider for i in await self.for_user(user_id)):
            raise ConflictError(f"{PROVIDER_TITLES[provider]} уже привязан. Чтобы заменить, сначала отвяжите его.")
        try:
            await self._insert(user_id, provider, subject, display, profile)
        except sqlite3.IntegrityError:
            raise ConflictError(f"{PROVIDER_TITLES[provider]} уже привязан к другому аккаунту.") from None
        return await self.find(provider, subject)

    async def unlink(self, user_id: int, identity_id: int) -> None:
        identities = await self.for_user(user_id)
        target = next((i for i in identities if i.id == identity_id), None)
        if target is None:
            raise NotFoundError("Способ входа не найден.")
        if len(identities) == 1:
            raise DomainError("Нельзя отвязать единственный способ входа.")
        if target.provider == "telegram" and target.subject == str(user_id):
            raise DomainError("Аккаунт создан в Telegram — этот способ входа отвязать нельзя.")
        await self.db.execute("DELETE FROM identities WHERE id = ? AND user_id = ?", (identity_id, user_id))

    async def ensure_telegram(self, user_id: int) -> None:
        """Регистрация в боте: аккаунт с Telegram ID получает способ входа «Telegram»."""
        if not is_telegram_born(user_id):
            return
        owner = await self.telegram_account(user_id)
        if owner is None:
            try:
                await self._insert(user_id, "telegram", str(user_id), "", None)
            except sqlite3.IntegrityError:
                pass

    async def check_can_register(self, user_id: int) -> None:
        if is_telegram_born(user_id):
            owner = await self.telegram_account(user_id)
            if owner is not None and owner != user_id:
                raise ConflictError("Этот Telegram привязан к аккаунту в приложении «насмену». "
                                    "Управляйте сменами в приложении — уведомления будут приходить сюда.")

    async def remove_all(self, user_id: int) -> None:
        """Удаление аккаунта: способы входа освобождаются, повторный вход создаст новый аккаунт."""
        await self.db.execute("DELETE FROM identities WHERE user_id = ?", (user_id,))

    async def _new_account_id(self) -> int:
        return await self.db.execute("INSERT INTO accounts (created_at) VALUES (?)", (self.clock.now().isoformat(),))

    async def _insert(self, user_id: int, provider: str, subject: str, display: str,
                      profile: dict[str, Any] | None, *, last_login: str | None = None) -> None:
        cur = await self.db.conn.execute(
            """INSERT INTO identities (user_id, provider, subject, display, profile, created_at, last_login_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (user_id, provider, subject, display[:120], dump_profile(profile), self.clock.now().isoformat(),
             last_login),
        )
        await self.db.conn.commit()
        return cur.lastrowid


def _check_provider(provider: str) -> None:
    if provider not in PROVIDERS:
        raise DomainError("Неизвестный способ входа.")
