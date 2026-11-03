from __future__ import annotations

from ..clock import Clock
from ..config import Settings
from ..db import Database
from ..models import User
from ..regions import region_of
from .errors import ConflictError, DomainError, NotFoundError
from .validation import clean_bank_name, clean_inn, clean_name, normalize_phone, parse_birth_date


class UserService:
    def __init__(self, db: Database, clock: Clock, settings: Settings, accounts=None, companies=None) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings
        self.accounts = accounts
        self.companies = companies

    async def get(self, user_id: int) -> User | None:
        row = await self.db.fetchone("SELECT * FROM users WHERE id = ? AND deleted = 0", (user_id,))
        return User.from_row(row) if row else None

    async def require(self, user_id: int) -> User:
        user = await self.get(user_id)
        if user is None:
            raise NotFoundError("Сначала зарегистрируйтесь: /start")
        return user

    def _region(self, city: str) -> str:
        region = region_of(city)
        if region is None:
            raise DomainError("Сервис работает только в Крыму, ДНР и ЛНР.")
        return region

    async def _ensure_new(self, user_id: int) -> None:
        if await self.get(user_id) is not None:
            raise ConflictError("Вы уже зарегистрированы.")
        if self.accounts is not None:
            await self.accounts.check_can_register(user_id)
        # Если пользователь ранее удалил аккаунт — освобождаем id под новую регистрацию,
        # сохраняя обезличенную историю смен под служебным отрицательным id.
        deleted = await self.db.fetchone("SELECT id FROM users WHERE id = ? AND deleted = 1", (user_id,))
        if deleted is not None:
            await self._archive_deleted(user_id)

    async def _archive_deleted(self, user_id: int) -> None:
        row = await self.db.fetchone("SELECT MIN(id) AS m FROM users")
        archive_id = min(row["m"] or 0, 0) - 1
        conn = self.db.conn
        await conn.execute("PRAGMA defer_foreign_keys = ON")
        await conn.execute("UPDATE users SET id = ? WHERE id = ?", (archive_id, user_id))
        for table, column in (("shifts", "employer_id"), ("bookings", "worker_id"),
                              ("payouts", "worker_id"), ("ratings", "from_id"), ("ratings", "to_id")):
            await conn.execute(f"UPDATE {table} SET {column} = ? WHERE {column} = ?", (archive_id, user_id))
        await conn.commit()

    async def register_worker(
        self, user_id: int, *, full_name: str, birth_date: str, phone: str, city: str, inn: str
    ) -> User:
        await self._ensure_new(user_id)
        now = self.clock.now()
        born = parse_birth_date(birth_date, now.date())
        await self.db.execute(
            """INSERT INTO users (id, role, full_name, phone, region, city, inn, birth_date,
                                  consent_at, created_at)
               VALUES (?, 'worker', ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                user_id, clean_name(full_name, field="ФИО"), normalize_phone(phone),
                self._region(city), city, clean_inn(inn, person_only=True),
                born.isoformat(), now.isoformat(), now.isoformat(),
            ),
        )
        await self._registered(user_id)
        return await self.require(user_id)

    async def register_employer(
        self, user_id: int, *, contact_name: str, phone: str, city: str, company_name: str = "", inn: str = "",
        company=None,
    ) -> User:
        """`company` — реквизиты, проверенные CompanyService.prepare (из приложения). Из бота приходят
        только название и ИНН — реквизиты компания заполнит в приложении до проверки."""
        await self._ensure_new(user_id)
        if company is not None:
            company_name, inn = company.short_name, company.inn
        now = self.clock.now()
        await self.db.execute(
            """INSERT INTO users (id, role, full_name, phone, region, city, inn, company_name,
                                  consent_at, created_at)
               VALUES (?, 'employer', ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                user_id, clean_name(contact_name, field="Контактное лицо"), normalize_phone(phone),
                self._region(city), city, clean_inn(inn, person_only=False),
                clean_name(company_name, field="Название компании", max_len=150),
                now.isoformat(), now.isoformat(),
            ),
        )
        if company is not None:
            await self.companies.save(user_id, company)
        await self._registered(user_id)
        return await self.require(user_id)

    async def _registered(self, user_id: int) -> None:
        if self.accounts is not None:
            await self.accounts.ensure_telegram(user_id)

    async def delete_account(self, user_id: int) -> None:
        """Отзыв согласия на обработку ПДн: обезличиваем данные, историю смен сохраняем."""
        await self.require(user_id)
        active = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM bookings WHERE worker_id = ? AND status IN ('booked', 'checked_in', 'checked_out')",
            (user_id,),
        )
        open_shifts = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM shifts WHERE employer_id = ? AND status = 'open'", (user_id,)
        )
        unpaid = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM payouts WHERE worker_id = ? AND status = 'pending'", (user_id,)
        )
        if active["n"] or open_shifts["n"]:
            raise ConflictError("Сначала завершите или отмените активные смены.")
        if unpaid["n"]:
            raise ConflictError("У вас есть невыплаченные смены. Удалить аккаунт можно после выплаты.")
        money = await self.db.fetchone(
            """SELECT (SELECT COALESCE(SUM(available), 0) FROM balances WHERE user_id = ?) AS balance,
                      (SELECT COUNT(*) FROM topups WHERE user_id = ? AND status = 'awaiting') AS topups""",
            (user_id, user_id))
        if money["balance"] or money["topups"]:
            raise ConflictError("На балансе компании остались деньги или есть неоплаченный счёт. "
                                "Напишите в поддержку — вернём остаток на расчётный счёт.")
        await self.db.execute(
            """UPDATE users SET deleted = 1, blocked = 1, notify_new = 0,
                      full_name = 'Удалённый пользователь', phone = '', inn = '', payout_bank = NULL,
                      tax_ogrnip = NULL,
                      birth_date = NULL, company_name = CASE WHEN company_name IS NULL THEN NULL
                                                         ELSE 'Удалённая компания' END
               WHERE id = ?""",
            (user_id,),
        )
        await self.db.execute(
            "UPDATE payment_methods SET status = 'removed', token = NULL, phone = NULL, provider_ref = NULL, "
            "confirmation_url = NULL, is_default = 0 WHERE user_id = ?", (user_id,))
        if self.companies is not None:
            await self.companies.anonymize(user_id)
        if self.accounts is not None:
            await self.accounts.remove_all(user_id)

    async def set_city(self, user_id: int, city: str) -> User:
        await self.db.execute(
            "UPDATE users SET city = ?, region = ? WHERE id = ?", (city, self._region(city), user_id)
        )
        return await self.require(user_id)

    async def set_notify(self, user_id: int, enabled: bool) -> None:
        await self.db.execute("UPDATE users SET notify_new = ? WHERE id = ?", (int(enabled), user_id))

    async def set_instant_payouts(self, user_id: int, enabled: bool) -> None:
        """Все выплаты исполнителя — мгновенно (1% за каждую, «Надёжным» бесплатно)."""
        await self.db.execute("UPDATE users SET instant_payouts = ? WHERE id = ?", (int(enabled), user_id))

    async def set_payout_bank(self, user_id: int, raw: str) -> User:
        """Банк для СБП из бота или старого профиля: это же становится основным способом выплат в кошельке."""
        from .wallet import upsert_sbp

        bank = clean_bank_name(raw)
        await self.db.execute("UPDATE users SET payout_bank = ? WHERE id = ? AND role = 'worker'", (bank, user_id))
        user = await self.require(user_id)
        if user.is_worker and user.phone:
            await upsert_sbp(self.db, self.clock.now().isoformat(), user_id, user.phone, bank)
        return user

    async def list_unverified_employers(self) -> list[User]:
        rows = await self.db.fetchall(
            "SELECT * FROM users WHERE role = 'employer' AND verified = 0 AND blocked = 0 AND deleted = 0 ORDER BY created_at"
        )
        return [User.from_row(r) for r in rows]

    async def verify_employer(self, user_id: int) -> User:
        user = await self.require(user_id)
        if not user.is_employer:
            raise DomainError("Пользователь не работодатель.")
        if self.companies is not None and await self.companies.get(user_id) is None:
            raise ConflictError("Компания ещё не заполнила реквизиты — подтвердить её пока нельзя.")
        await self.db.execute("UPDATE users SET verified = 1 WHERE id = ?", (user_id,))
        return await self.require(user_id)

    async def set_blocked(self, user_id: int, blocked: bool) -> User:
        await self.require(user_id)
        await self.db.execute("UPDATE users SET blocked = ? WHERE id = ?", (int(blocked), user_id))
        if not blocked:
            await self.db.execute("UPDATE users SET strikes = 0 WHERE id = ?", (user_id,))
        return await self.require(user_id)

    async def add_strike(self, user_id: int) -> User:
        """Штраф исполнителю (поздняя отмена, невыход). Блокирует при достижении лимита."""
        await self.db.execute(
            """UPDATE users SET strikes = strikes + 1,
                      blocked = CASE WHEN strikes + 1 >= ? THEN 1 ELSE blocked END
               WHERE id = ?""",
            (self.settings.max_strikes, user_id),
        )
        return await self.require(user_id)

    async def worker_ids_for_city(self, city: str) -> list[int]:
        rows = await self.db.fetchall(
            "SELECT id FROM users WHERE role = 'worker' AND city = ? AND notify_new = 1 AND blocked = 0 AND deleted = 0",
            (city,),
        )
        return [r["id"] for r in rows]
