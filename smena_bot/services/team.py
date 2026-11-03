"""Своя команда компании, уровни исполнителей, видимость смен и контактов, перевод в штат.

«Своя команда» — исполнители, с которыми у компании уже есть отношения:
* invite — пришли по коду приглашения компании и раньше у неё не работали → сразу ставка команды;
* platform — вступили по коду, но познакомились через сервис → ставка команды после NEW_PAIR_SHIFTS смен;
* auto — добавлены автоматически после NEW_PAIR_SHIFTS подтверждённых смен пары.

Ставка команды для смены считается на момент начала смены (`is_team`), поэтому удаление из команды
или смена тарифа задним числом цену прошедших смен не меняют.
"""
from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..clock import Clock
from ..config import Settings
from ..db import Database
from ..models import Shift, User
from . import pricing
from .errors import ConflictError, DomainError, NotFoundError, PermissionDeniedError
from .users import UserService
from .wallet import credit_balance, debit_balance

CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # без 0/O и 1/I — код диктуют голосом
CODE_LEN = 8
CONTACTS_BEFORE = timedelta(hours=2)   # до первой смены пары контакты видны за 2 часа до начала

REGULAR_SHIFTS = 3
RELIABLE_SHIFTS = 10
RELIABLE_RATING = 4.7
RELIABLE_MIN_RATINGS = 3
CLEAN_DAYS = 60                        # «Надёжный» — без невыходов и поздних отмен за N дней
LEVEL_TITLES = {"new": "Новичок", "regular": "Опытный", "reliable": "Надёжный"}
HIRED_TEXT = ("Вы перешли в штат этой компании. По закону о самозанятых (422-ФЗ) брать её смены "
              "как самозанятый нельзя два года после увольнения.")


@dataclass(frozen=True)
class Member:
    id: int
    employer_id: int
    worker_id: int
    source: str
    status: str
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_row(cls, row) -> "Member":
        return cls(row["id"], row["employer_id"], row["worker_id"], row["source"], row["status"],
                   datetime.fromisoformat(row["created_at"]), datetime.fromisoformat(row["updated_at"]))


@dataclass(frozen=True)
class Transfer:
    """Предложение перейти в штат компании."""
    id: int
    employer_id: int
    worker_id: int
    fee: int
    hours: float
    message: str
    status: str
    created_at: datetime
    decided_at: datetime | None

    @classmethod
    def from_row(cls, row) -> "Transfer":
        return cls(row["id"], row["employer_id"], row["worker_id"], row["fee"], row["hours"], row["message"],
                   row["status"], datetime.fromisoformat(row["created_at"]),
                   datetime.fromisoformat(row["decided_at"]) if row["decided_at"] else None)


@dataclass(frozen=True)
class PairStats:
    completed: int     # подтверждённых смен пары
    hours: float       # отработано часов в паре

    @property
    def new_pair_left(self) -> int:
        return max(pricing.NEW_PAIR_SHIFTS - self.completed, 0)


@dataclass(frozen=True)
class MemberView:
    member: Member
    worker: User
    stats: PairStats
    team_rate: bool            # следующие смены — по ставке команды
    hire_fee: int              # цена перевода в штат сейчас, ₽ с НДС
    offer: Transfer | None     # действующее предложение перейти в штат


@dataclass(frozen=True)
class TeamView:
    member: Member
    employer: User
    stats: PairStats


@dataclass(frozen=True)
class Level:
    code: str                  # new | regular | reliable
    completed: int
    rating: float | None
    rating_count: int
    clean: bool                # нет невыходов и поздних отмен за CLEAN_DAYS
    instant_free: bool
    early_access: bool
    hint: str                  # что сделать для следующего уровня

    @property
    def title(self) -> str:
        return LEVEL_TITLES[self.code]

    @property
    def perks(self) -> list[str]:
        if self.code == "reliable":
            return ["Мгновенные выплаты бесплатно", "Ранний доступ к новым сменам", "Значок «Надёжный» для компаний"]
        if self.code == "regular":
            return ["Мгновенная выплата за 1%", "Можно вступать в команды компаний"]
        return ["Мгновенная выплата за 1%"]


class TeamService:
    def __init__(self, db: Database, clock: Clock, settings: Settings, users: UserService) -> None:
        self.db = db
        self.clock = clock
        self.settings = settings
        self.users = users

    # --- код приглашения -------------------------------------------------------------------
    async def code(self, employer_id: int, *, regenerate: bool = False) -> str:
        employer = await self._employer(employer_id)
        if employer.team_code and not regenerate:
            return employer.team_code
        for _ in range(10):
            code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))
            try:
                await self.db.execute("UPDATE users SET team_code = ? WHERE id = ?", (code, employer_id))
                return code
            except sqlite3.IntegrityError:  # совпал с чужим кодом — пробуем ещё раз
                continue
        raise DomainError("Не удалось создать код приглашения, попробуйте ещё раз.")

    def invite_link(self, code: str, bot_username: str | None = None) -> str:
        if bot_username:
            return f"https://t.me/{bot_username}?start=team_{code}"
        return f"{self.settings.public_url.rstrip('/')}/team/{code}"

    async def _employer(self, employer_id: int) -> User:
        employer = await self.users.require(employer_id)
        if not employer.is_employer:
            raise PermissionDeniedError("Своя команда есть только у компаний.")
        return employer

    @staticmethod
    def normalize_code(code: str) -> str:
        code = (code or "").strip().upper().replace(" ", "").replace("-", "")
        if code.startswith("TEAM_"):
            code = code[5:]
        return code

    # --- состав ----------------------------------------------------------------------------
    async def member(self, employer_id: int, worker_id: int) -> Member | None:
        row = await self.db.fetchone("SELECT * FROM team_members WHERE employer_id = ? AND worker_id = ?",
                                     (employer_id, worker_id))
        return Member.from_row(row) if row else None

    async def join(self, worker_id: int, code: str) -> tuple[Member, User]:
        """Исполнитель вступает в команду по коду компании."""
        worker = await self.users.require(worker_id)
        if not worker.is_worker:
            raise PermissionDeniedError("Вступить в команду может только исполнитель.")
        code = self.normalize_code(code)
        row = await self.db.fetchone("SELECT * FROM users WHERE team_code = ? AND role = 'employer'", (code,)) \
            if code else None
        if row is None:
            raise NotFoundError("Код команды не найден. Проверьте его у компании.")
        employer = User.from_row(row)
        existing = await self.member(employer.id, worker_id)
        now = self.clock.now().isoformat()
        if existing and existing.status == "hired":
            raise ConflictError(HIRED_TEXT)
        if existing and existing.status == "active":
            return existing, employer
        if existing:
            await self.db.execute("UPDATE team_members SET status = 'active', updated_at = ? WHERE id = ?",
                                  (now, existing.id))
        else:
            met = await self.db.fetchone(
                """SELECT 1 FROM bookings b JOIN shifts s ON s.id = b.shift_id
                   WHERE s.employer_id = ? AND b.worker_id = ? LIMIT 1""", (employer.id, worker_id))
            await self.db.execute(
                """INSERT INTO team_members (employer_id, worker_id, source, status, created_at, updated_at)
                   VALUES (?, ?, ?, 'active', ?, ?)""",
                (employer.id, worker_id, "platform" if met else "invite", now, now))
        return await self.member(employer.id, worker_id), employer

    async def leave(self, worker_id: int, employer_id: int) -> None:
        member = await self.member(employer_id, worker_id)
        if member is None or member.status != "active":
            raise NotFoundError("Вы не состоите в этой команде.")
        await self._set_status(member, "removed")

    async def remove(self, employer_id: int, worker_id: int) -> None:
        member = await self.member(employer_id, worker_id)
        if member is None or member.status != "active":
            raise NotFoundError("Исполнителя нет в вашей команде.")
        await self._set_status(member, "removed")

    async def _set_status(self, member: Member, status: str) -> None:
        await self.db.execute("UPDATE team_members SET status = ?, updated_at = ? WHERE id = ?",
                              (status, self.clock.now().isoformat(), member.id))

    async def on_completed(self, booking_id: int) -> Member | None:
        """После NEW_PAIR_SHIFTS-й подтверждённой смены пары исполнитель попадает в команду сам."""
        row = await self.db.fetchone(
            "SELECT s.employer_id, b.worker_id FROM bookings b JOIN shifts s ON s.id = b.shift_id WHERE b.id = ?",
            (booking_id,))
        if row is None:
            return None
        employer_id, worker_id = row["employer_id"], row["worker_id"]
        if await self.member(employer_id, worker_id) is not None:
            return None
        stats = await self.pair_stats(employer_id, worker_id)
        if stats.completed < pricing.NEW_PAIR_SHIFTS:
            return None
        now = self.clock.now().isoformat()
        await self.db.execute(
            """INSERT OR IGNORE INTO team_members (employer_id, worker_id, source, status, created_at, updated_at)
               VALUES (?, ?, 'auto', 'active', ?, ?)""", (employer_id, worker_id, now, now))
        return await self.member(employer_id, worker_id)

    async def pair_stats(self, employer_id: int, worker_id: int, *, before: datetime | None = None) -> PairStats:
        sql = """SELECT COUNT(*) AS n, COALESCE(SUM((julianday(s.ends_at) - julianday(s.starts_at)) * 24), 0) AS h
                 FROM bookings b JOIN shifts s ON s.id = b.shift_id
                 WHERE s.employer_id = ? AND b.worker_id = ? AND b.status = 'completed'"""
        params: list = [employer_id, worker_id]
        if before is not None:
            sql += " AND s.starts_at < ?"
            params.append(before.isoformat())
        row = await self.db.fetchone(sql, params)
        return PairStats(row["n"], round(row["h"], 1))

    async def is_team(self, employer_id: int, worker_id: int, at: datetime) -> bool:
        """Ставка «своя команда» для смены, начинающейся в `at`."""
        member = await self.member(employer_id, worker_id)
        if (member and member.source in ("invite", "auto") and member.created_at <= at
                and (member.status != "removed" or member.updated_at > at)):
            return True
        return (await self.pair_stats(employer_id, worker_id, before=at)).completed >= pricing.NEW_PAIR_SHIFTS

    async def is_member(self, employer_id: int, worker_id: int) -> bool:
        member = await self.member(employer_id, worker_id)
        return member is not None and member.status == "active"

    async def is_hired(self, employer_id: int, worker_id: int) -> bool:
        member = await self.member(employer_id, worker_id)
        return member is not None and member.status == "hired"

    async def members(self, employer_id: int) -> list[MemberView]:
        employer = await self._employer(employer_id)
        rows = await self.db.fetchall(
            "SELECT * FROM team_members WHERE employer_id = ? AND status IN ('active', 'hired') ORDER BY id",
            (employer_id,))
        now = self.clock.now()
        views = []
        for row in rows:
            member = Member.from_row(row)
            worker = await self.users.get(member.worker_id)
            if worker is None:
                continue
            stats = await self.pair_stats(employer_id, worker.id)
            views.append(MemberView(member, worker, stats, await self.is_team(employer_id, worker.id, now),
                                    await self.hire_price(employer, stats),
                                    await self._pending_offer(employer_id, worker.id)))
        return views

    async def teams_of(self, worker_id: int) -> list[TeamView]:
        rows = await self.db.fetchall(
            "SELECT * FROM team_members WHERE worker_id = ? AND status = 'active' ORDER BY id", (worker_id,))
        views = []
        for row in rows:
            member = Member.from_row(row)
            employer = await self.users.get(member.employer_id)
            if employer is not None:
                views.append(TeamView(member, employer, await self.pair_stats(employer.id, worker_id)))
        return views

    async def member_ids(self, employer_id: int) -> list[int]:
        rows = await self.db.fetchall(
            """SELECT t.worker_id FROM team_members t JOIN users u ON u.id = t.worker_id
               WHERE t.employer_id = ? AND t.status = 'active' AND u.blocked = 0 AND u.deleted = 0""",
            (employer_id,))
        return [r["worker_id"] for r in rows]

    async def recipients(self, shift: Shift, wave: str = "first") -> list[int]:
        """Кому разослать новую смену. first — сразу после публикации: своя команда, а в окне раннего
        доступа ещё «Надёжные» (иначе — все подписчики города); rest — остальным после окна;
        replacement — гарантия выхода: всем, кто может взять замену."""
        team = await self.member_ids(shift.employer_id)
        if shift.audience == "team":
            ids = team if wave in ("first", "replacement") else []
        else:
            city = await self.users.worker_ids_for_city(shift.city)
            if wave == "first" and self.early_until(shift) is not None:
                ids = team + [w for w in city if await self.is_reliable(w)]
            elif wave == "rest":
                first = set(team)
                ids = [w for w in city if w not in first and not await self.is_reliable(w)]
            else:
                ids = team + city
        hired = {r["worker_id"] for r in await self.db.fetchall(
            "SELECT worker_id FROM team_members WHERE employer_id = ? AND status = 'hired'", (shift.employer_id,))}
        booked = {r["worker_id"] for r in await self.db.fetchall(
            "SELECT worker_id FROM bookings WHERE shift_id = ? AND status IN ('booked', 'checked_in', 'checked_out')",
            (shift.id,))}
        seen: set[int] = set()
        result = []
        for worker_id in ids:
            if worker_id in seen or worker_id in hired or worker_id in booked or worker_id == shift.employer_id:
                continue
            seen.add(worker_id)
            result.append(worker_id)
        return result

    # --- уровни исполнителей ---------------------------------------------------------------
    async def level(self, worker: User) -> Level:
        completed = (await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM bookings WHERE worker_id = ? AND status = 'completed'", (worker.id,)))["n"]
        since = (self.clock.now() - timedelta(days=CLEAN_DAYS)).isoformat()
        bad = (await self.db.fetchone(
            """SELECT COUNT(*) AS n FROM bookings b JOIN shifts s ON s.id = b.shift_id
               WHERE b.worker_id = ? AND b.status IN ('no_show', 'late_cancel') AND s.starts_at >= ?""",
            (worker.id, since)))["n"]
        clean = bad == 0 and worker.strikes == 0
        rating_ok = worker.rating_count < RELIABLE_MIN_RATINGS or (worker.rating or 0) >= RELIABLE_RATING
        if completed >= RELIABLE_SHIFTS and clean and rating_ok:
            code, hint = "reliable", ""
        else:
            code = "regular" if completed >= REGULAR_SHIFTS else "new"
            parts = []
            if completed < RELIABLE_SHIFTS:
                parts.append(f"ещё {RELIABLE_SHIFTS - completed} подтверждённых смен")
            if not clean:
                parts.append(f"{CLEAN_DAYS} дней без невыходов, поздних отмен и штрафов")
            if not rating_ok:
                parts.append(f"рейтинг от {RELIABLE_RATING:.1f}".replace(".", ","))
            hint = "До «Надёжного»: " + ", ".join(parts)
        return Level(code, completed, worker.rating, worker.rating_count, clean, code == "reliable",
                     code == "reliable", hint)

    async def is_reliable(self, worker_id: int) -> bool:
        worker = await self.users.get(worker_id)
        return worker is not None and worker.is_worker and (await self.level(worker)).code == "reliable"

    async def reliable_ids(self, city: str) -> list[int]:
        ids = []
        for worker_id in await self.users.worker_ids_for_city(city):
            if await self.is_reliable(worker_id):
                ids.append(worker_id)
        return ids

    # --- видимость смен и контактов --------------------------------------------------------
    def early_until(self, shift: Shift) -> datetime | None:
        """До какого момента смену видят только своя команда и «Надёжные» (None — видна всем)."""
        minutes = self.settings.early_access_min
        if (not self.settings.tariffs_enabled or minutes <= 0 or shift.urgent or shift.audience == "team"
                or shift.published_at is None):
            return None
        until = shift.published_at + timedelta(minutes=minutes)
        return until if until > self.clock.now() else None

    async def check_can_book(self, worker: User, shift: Shift) -> None:
        member = await self.member(shift.employer_id, worker.id)
        if member is not None and member.status == "hired":
            raise PermissionDeniedError(HIRED_TEXT)
        in_team = member is not None and member.status == "active"
        if shift.audience == "team" and not in_team:
            raise PermissionDeniedError("Эта смена — только для своей команды компании.")
        until = self.early_until(shift)
        if until is not None and not in_team and not await self.is_reliable(worker.id):
            raise ConflictError(f"Сейчас смену видят только своя команда компании и «Надёжные» исполнители. "
                                f"Запись для всех откроется в {until:%H:%M}.")

    async def contacts_open(self, employer_id: int, worker_id: int, shift: Shift) -> bool:
        """Телефоны сторон видны после первой совместной смены, своей команде — сразу,
        остальным — за CONTACTS_BEFORE до начала, чтобы договориться о проходе на объект."""
        if await self.is_member(employer_id, worker_id):
            return True
        if (await self.pair_stats(employer_id, worker_id)).completed > 0:
            return True
        return self.clock.now() >= shift.starts_at - CONTACTS_BEFORE

    # --- выплаты -------------------------------------------------------------------------
    async def payout_terms(self, worker_id: int, amount: int) -> tuple[bool, int, str | None]:
        """(мгновенная?, удержание, когда можно выплачивать) для нового начисления."""
        now = self.clock.now()
        if not self.settings.tariffs_enabled:
            return False, 0, None
        worker = await self.users.get(worker_id)
        reliable = await self.is_reliable(worker_id)
        if reliable or (worker is not None and worker.instant_payouts):
            return True, pricing.instant_fee(amount, reliable), now.isoformat()
        return False, 0, (now + timedelta(hours=self.settings.payout_delay_h)).isoformat()

    async def accrue(self, booking_id: int, worker_id: int, amount: int) -> None:
        """Начисление оплаты за смену (подтверждение, автоподтверждение или решение спора)."""
        instant, fee, available_at = await self.payout_terms(worker_id, amount)
        await self.db.execute(
            """INSERT OR IGNORE INTO payouts (booking_id, worker_id, amount, created_at, instant, instant_fee,
                   available_at) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (booking_id, worker_id, amount, self.clock.now().isoformat(), int(instant), fee, available_at))

    async def make_instant(self, worker_id: int, payout_id: int) -> int:
        """«Получить сейчас»: обычная выплата становится мгновенной. Возвращает удержание, ₽."""
        if not self.settings.tariffs_enabled:
            raise DomainError("Мгновенные выплаты не подключены.")
        row = await self.db.fetchone("SELECT * FROM payouts WHERE id = ? AND worker_id = ?", (payout_id, worker_id))
        if row is None:
            raise NotFoundError("Выплата не найдена.")
        if row["status"] != "pending" or row["provider_payout_id"]:
            raise ConflictError("Эта выплата уже отправлена.")
        if row["instant"]:
            return row["instant_fee"]
        fee = pricing.instant_fee(row["amount"], await self.is_reliable(worker_id))
        await self.db.execute(
            "UPDATE payouts SET instant = 1, instant_fee = ?, available_at = ? WHERE id = ? AND instant = 0",
            (fee, self.clock.now().isoformat(), payout_id))
        return fee

    # --- перевод в штат ------------------------------------------------------------------
    async def hire_price(self, employer: User, stats: PairStats) -> int:
        fee = pricing.hire_fee(pricing.tariff(employer.tariff), stats.hours)
        return pricing.with_vat(fee, self.settings.vat_pct) if self.settings.tariffs_enabled else 0

    async def _pending_offer(self, employer_id: int, worker_id: int) -> Transfer | None:
        row = await self.db.fetchone(
            "SELECT * FROM staff_transfers WHERE employer_id = ? AND worker_id = ? AND status = 'pending'",
            (employer_id, worker_id))
        return Transfer.from_row(row) if row else None

    async def transfer(self, transfer_id: int) -> Transfer:
        row = await self.db.fetchone("SELECT * FROM staff_transfers WHERE id = ?", (transfer_id,))
        if row is None:
            raise NotFoundError("Предложение не найдено.")
        return Transfer.from_row(row)

    async def offer_hire(self, employer_id: int, worker_id: int, message: str = "") -> Transfer:
        """Компания предлагает исполнителю перейти в штат. Плата за перевод списывается с баланса сразу
        и возвращается, если исполнитель откажется или предложение истечёт."""
        employer = await self._employer(employer_id)
        stats = await self.pair_stats(employer_id, worker_id)
        member = await self.member(employer_id, worker_id)
        if stats.completed == 0 and (member is None or member.status != "active"):
            raise NotFoundError("Перевести в штат можно исполнителя, который работал у вас или состоит в команде.")
        if member is not None and member.status == "hired":
            raise ConflictError("Исполнитель уже перешёл в ваш штат.")
        if await self._pending_offer(employer_id, worker_id):
            raise ConflictError("Предложение уже отправлено — ждём ответа исполнителя.")
        fee = await self.hire_price(employer, stats)
        now = self.clock.now().isoformat()
        if fee and not await debit_balance(self.db, now, employer_id, fee, kind="hire",
                                           comment=f"Перевод исполнителя в штат ({stats.hours:g} ч пары)"):
            raise ConflictError(f"Перевод в штат стоит {fee} ₽ с НДС — на балансе компании недостаточно денег. "
                                "Пополните баланс по счёту в кошельке.")
        transfer_id = await self.db.execute(
            """INSERT INTO staff_transfers (employer_id, worker_id, fee, hours, message, status, created_at)
               VALUES (?, ?, ?, ?, ?, 'pending', ?)""",
            (employer_id, worker_id, fee, stats.hours, message.strip()[:500], now))
        return await self.transfer(transfer_id)

    async def offers_for_worker(self, worker_id: int) -> list[tuple[Transfer, User]]:
        rows = await self.db.fetchall(
            "SELECT * FROM staff_transfers WHERE worker_id = ? AND status = 'pending' ORDER BY id", (worker_id,))
        result = []
        for row in rows:
            employer = await self.users.get(row["employer_id"])
            if employer is not None:
                result.append((Transfer.from_row(row), employer))
        return result

    async def decide_hire(self, worker_id: int, transfer_id: int, accept: bool) -> Transfer:
        transfer = await self.transfer(transfer_id)
        if transfer.worker_id != worker_id:
            raise NotFoundError("Предложение не найдено.")
        if accept:
            active = await self.db.fetchone(
                """SELECT 1 FROM bookings b JOIN shifts s ON s.id = b.shift_id WHERE s.employer_id = ?
                   AND b.worker_id = ? AND b.status IN ('booked', 'checked_in', 'checked_out')""",
                (transfer.employer_id, worker_id))
            if active:
                raise ConflictError("Сначала завершите или отмените текущие смены у этой компании.")
        return await self._close_offer(transfer, "accepted" if accept else "declined")

    async def cancel_hire(self, employer_id: int, transfer_id: int) -> Transfer:
        transfer = await self.transfer(transfer_id)
        if transfer.employer_id != employer_id:
            raise NotFoundError("Предложение не найдено.")
        return await self._close_offer(transfer, "cancelled")

    async def _close_offer(self, transfer: Transfer, status: str) -> Transfer:
        now = self.clock.now().isoformat()
        changed = await self.db.execute_rowcount(
            "UPDATE staff_transfers SET status = ?, decided_at = ? WHERE id = ? AND status = 'pending'",
            (status, now, transfer.id))
        if changed != 1:
            raise ConflictError("По этому предложению уже есть ответ.")
        if status == "accepted":
            member = await self.member(transfer.employer_id, transfer.worker_id)
            if member is None:
                await self.db.execute(
                    """INSERT INTO team_members (employer_id, worker_id, source, status, created_at, updated_at)
                       VALUES (?, ?, 'platform', 'hired', ?, ?)""", (transfer.employer_id, transfer.worker_id, now, now))
            else:
                await self._set_status(member, "hired")
        elif transfer.fee:
            await credit_balance(self.db, now, transfer.employer_id, transfer.fee, kind="refund",
                                 comment="Возврат платы за перевод в штат: предложение не принято")
        return await self.transfer(transfer.id)

    async def expire_offers(self) -> list[Transfer]:
        deadline = (self.clock.now() - timedelta(days=self.settings.hire_offer_days)).isoformat()
        rows = await self.db.fetchall(
            "SELECT * FROM staff_transfers WHERE status = 'pending' AND created_at <= ? ORDER BY id LIMIT 50",
            (deadline,))
        expired = []
        for row in rows:
            try:
                expired.append(await self._close_offer(Transfer.from_row(row), "expired"))
            except ConflictError:
                continue
        return expired
