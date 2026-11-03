"""Налоговый статус исполнителя: брать смены могут только самозанятые (НПД) или ИП."""
from __future__ import annotations

import logging
from datetime import timedelta

from ..clock import Clock
from ..config import Settings
from ..db import Database
from ..models import User
from .errors import PermissionDeniedError
from .npd import MY_TAX_URL, NpdBusy, NpdChecker, NpdFailed
from .registry import Registry, RegistryUnavailable

log = logging.getLogger(__name__)

STATUSES = ("pending", "confirmed", "not_registered", "error")
FORM_TITLES = {"npd": "Самозанятый (НПД)", "ip": "Индивидуальный предприниматель"}
MANUAL_RECHECK = timedelta(seconds=60)

HOW_TO_REGISTER = (
    "Оформите статус самозанятого в приложении «Мой налог» — это бесплатно и занимает 5–10 минут: "
    "нужен паспорт или вход через Госуслуги. Затем нажмите «Проверить снова»."
)
MESSAGES = {
    "pending": "Проверяем ваш статус самозанятого в ФНС — обычно это занимает пару минут.",
    "confirmed": "",
    "not_registered": "По данным ФНС вы не самозанятый и не ИП. Брать смены могут только самозанятые или ИП. "
                      + HOW_TO_REGISTER,
    "error": "Сервис ФНС сейчас не отвечает — проверим статус автоматически чуть позже.",
}


class TaxStatusRequired(PermissionDeniedError):
    code = "tax_status_required"


def status_message(user: User) -> str:
    if user.tax_status == "confirmed":
        return f"Статус подтверждён: {FORM_TITLES.get(user.tax_form or 'npd', '')}."
    return MESSAGES.get(user.tax_status, MESSAGES["pending"])


def require_can_book(user: User) -> None:
    if not user.can_book:
        raise TaxStatusRequired(status_message(user))


class TaxService:
    def __init__(self, db: Database, clock: Clock, settings: Settings, npd: NpdChecker, registry: Registry,
                 users) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings
        self.npd = npd
        self.registry = registry
        self.users = users

    @property
    def my_tax_url(self) -> str:
        return MY_TAX_URL

    async def _resolve(self, inn: str) -> tuple[str, str | None, str | None]:
        """(статус, форма, ОГРНИП). Сначала НПД в ФНС, затем — действующий ИП в ЕГРИП."""
        failed = False
        try:
            result = await self.npd.status(inn, self.clock.now().date())
            if result.registered:
                return "confirmed", "npd", None
        except NpdBusy:
            return "pending", None, None
        except NpdFailed:
            failed = True
        try:
            info = await self.registry.find_company(inn)
        except RegistryUnavailable:
            info = None
        if info is not None and info.legal_form == "ip" and info.active:
            return "confirmed", "ip", info.ogrn or None
        return ("error" if failed else "not_registered"), None, None

    async def check(self, user_id: int, *, force: bool = True) -> User:
        """Проверка сейчас. Неудача связи не снимает уже подтверждённый статус."""
        user = await self.users.require(user_id)
        if not user.is_worker:
            raise PermissionDeniedError("Налоговый статус проверяется только у исполнителей.")
        now = self.clock.now()
        if (not force and user.tax_checked_at and user.tax_status != "pending"
                and now - user.tax_checked_at < MANUAL_RECHECK):
            return user
        status, form, ogrnip = await self._resolve(user.inn)
        if status in ("pending", "error") and user.tax_status == "confirmed":
            return user
        if status == "pending":
            await self.db.execute("UPDATE users SET tax_status = 'pending' WHERE id = ?", (user_id,))
        else:
            await self.db.execute(
                "UPDATE users SET tax_status = ?, tax_form = ?, tax_ogrnip = ?, tax_checked_at = ? WHERE id = ?",
                (status, form, ogrnip, now.isoformat(), user_id))
        if status != user.tax_status:
            log.info("tax status user=%s %s -> %s", user_id, user.tax_status, status)
        return await self.users.require(user_id)

    async def due(self, limit: int) -> list[int]:
        """Кого проверить в фоне: новых, после сбоя ФНС и давно подтверждённых."""
        now = self.clock.now()
        retry = (now - timedelta(minutes=self.settings.npd_retry_min)).isoformat()
        stale = (now - timedelta(days=self.settings.npd_recheck_days)).isoformat()
        rows = await self.db.fetchall(
            """SELECT id FROM users WHERE role = 'worker' AND deleted = 0 AND blocked = 0 AND (
                   tax_status = 'pending'
                   OR (tax_status = 'error' AND (tax_checked_at IS NULL OR tax_checked_at < ?))
                   OR (tax_status = 'confirmed' AND (tax_checked_at IS NULL OR tax_checked_at < ?)))
               ORDER BY tax_status = 'confirmed', COALESCE(tax_checked_at, created_at) LIMIT ?""",
            (retry, stale, limit),
        )
        return [r["id"] for r in rows]

    async def process_due(self, limit: int | None = None) -> list[tuple[User, str]]:
        """Фоновая проверка в пределах лимита ФНС. Возвращает (исполнитель, прежний статус) для изменившихся."""
        changed: list[tuple[User, str]] = []
        for user_id in await self.due(limit or max(self.settings.npd_rate_per_min, 1)):
            before = await self.users.require(user_id)
            after = await self.check(user_id)
            if after.tax_status != before.tax_status:
                changed.append((after, before.tax_status))
            elif after.tax_status == "pending":
                break  # лимит ФНС исчерпан — продолжим на следующем проходе
        return changed

    async def set_inn(self, user_id: int, inn: str) -> User:
        """Исправить ИНН можно, пока статус не подтверждён."""
        user = await self.users.require(user_id)
        if user.tax_status == "confirmed" and user.inn != inn:
            raise PermissionDeniedError("Статус по этому ИНН уже подтверждён — изменить ИНН может поддержка.")
        if user.inn != inn:
            await self.db.execute(
                "UPDATE users SET inn = ?, tax_status = 'pending', tax_form = NULL, tax_ogrnip = NULL, "
                "tax_checked_at = NULL WHERE id = ?", (inn, user_id))
        return await self.users.require(user_id)
