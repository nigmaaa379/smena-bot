"""Свои отчёты о падениях приложений — без сторонних SDK: данные остаются на нашем сервере.

Android ловит необработанные исключения (UncaughtExceptionHandler) и узнаёт об ANR и нативных падениях
из ApplicationExitInfo, iOS получает диагностику MetricKit (MXCrashDiagnostic, MXHangDiagnostic).
Приложение сохраняет отчёт на устройстве и отправляет его при следующем запуске (`POST /api/v1/crashes`).

Одинаковые падения группируются по сигнатуре: платформа, вид, тип исключения и верхние кадры стека без
номеров строк и адресов. В отчёте нет персональных данных: только id пользователя (если вошёл), версия
приложения и ОС, модель устройства. Решённое падение, повторившееся в более новой версии, открывается снова.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..clock import Clock
from ..db import Database
from .errors import DomainError, NotFoundError

PLATFORMS = ("ios", "android")
KINDS = ("crash", "anr", "native", "hang")
STATUSES = ("new", "resolved", "ignored")
KIND_TITLES = {"crash": "Падение", "anr": "Зависание (ANR)", "native": "Нативное падение", "hang": "Зависание"}
TITLE_MAX = 200
MESSAGE_MAX = 2000
STACK_MAX = 48 * 1024          # всё тело запроса — не больше 64 КБ
META_MAX = 80
SIGNATURE_FRAMES = 6
RETENTION_DAYS = 90
MAX_GROUPS = 5000              # предохранитель: группы сверх лимита вытесняются самыми старыми

_LINE_NO = re.compile(r":\d+\)")                       # (Foo.kt:42) → (Foo.kt)
_HEX = re.compile(r"0x[0-9a-fA-F]+")
_OFFSET = re.compile(r"\s\+\s?\d+")                    # «+ 120» в стеках iOS
_DIGITS = re.compile(r"\d+")
_FRAME_HINT = re.compile(r"^\s*(at\s|#\d+|\d+\s+\S+\s+0x|\S+\s+0x)")


class InvalidCrash(DomainError):
    code = "validation_failed"


@dataclass(frozen=True)
class CrashReport:
    id: int
    signature: str
    platform: str
    kind: str
    title: str
    message: str
    stack: str
    app_version: str
    first_version: str
    os_version: str
    device: str
    user_id: int | None
    count: int
    status: str
    first_seen: datetime
    last_seen: datetime

    @property
    def kind_title(self) -> str:
        return KIND_TITLES.get(self.kind, self.kind)

    @classmethod
    def from_row(cls, row) -> "CrashReport":
        return cls(id=row["id"], signature=row["signature"], platform=row["platform"], kind=row["kind"],
                   title=row["title"], message=row["message"], stack=row["stack"], app_version=row["app_version"],
                   first_version=row["first_version"], os_version=row["os_version"], device=row["device"],
                   user_id=row["user_id"], count=row["count"], status=row["status"],
                   first_seen=datetime.fromisoformat(row["first_seen"]),
                   last_seen=datetime.fromisoformat(row["last_seen"]))


def _clean(value: str | None, limit: int) -> str:
    text = (value or "").replace("\x00", "").strip()
    return text[:limit]


def frames(stack: str) -> list[str]:
    """Кадры стека, по которым группируем: строки «at …» (JVM) или «N  Module  0x…» (Apple)."""
    lines = [line.strip() for line in (stack or "").splitlines() if line.strip()]
    picked = [line for line in lines if _FRAME_HINT.match(line)] or lines[1:] or lines
    return [_normalize(line) for line in picked[:SIGNATURE_FRAMES]]


def _normalize(frame: str) -> str:
    frame = _LINE_NO.sub(")", frame)
    frame = _HEX.sub("", frame)
    frame = _OFFSET.sub("", frame)
    frame = re.sub(r"^#?\d+\s+", "", frame)             # номер кадра
    frame = re.sub(r"\$\$?[Ll]ambda\$?\w*", "$lambda", frame)
    return re.sub(r"\s+", " ", frame).strip()


def signature(platform: str, kind: str, title: str, stack: str) -> str:
    exc_type = _DIGITS.sub("#", title.split(":", 1)[0].strip())[:120]
    raw = "\n".join([platform, kind, exc_type, *frames(stack)])
    return hashlib.sha256(raw.encode()).hexdigest()[:40]


def _version_key(version: str) -> tuple:
    """«1.4.2 (57)» → (1, 4, 2, 57): сравниваем версии, чтобы понять, что решённое падение вернулось."""
    return tuple(int(x) for x in re.findall(r"\d+", version or "")[:4])


class CrashService:
    def __init__(self, db: Database, clock: Clock) -> None:
        self.db = db
        self.clock = clock

    async def record(self, *, platform: str, kind: str, title: str, message: str = "", stack: str = "",
                     app_version: str = "", os_version: str = "", device: str = "",
                     user_id: int | None = None) -> tuple[CrashReport, bool]:
        """Сохранить отчёт. Возвращает группу и признак «новая или открылась заново»."""
        platform = (platform or "").strip().lower()
        kind = (kind or "crash").strip().lower()
        if platform not in PLATFORMS:
            raise InvalidCrash("Платформа: ios или android.")
        if kind not in KINDS:
            raise InvalidCrash("Вид: crash, anr, native или hang.")
        stack = _clean(stack, STACK_MAX)
        title = _clean(title, TITLE_MAX) or (stack.splitlines()[0][:TITLE_MAX] if stack else "")
        if not title:
            raise InvalidCrash("Нужен заголовок или стек падения.")
        message = _clean(message, MESSAGE_MAX)
        app_version, os_version, device = (_clean(v, META_MAX) for v in (app_version, os_version, device))
        sig = signature(platform, kind, title, stack)
        now = self.clock.now().isoformat()
        row = await self.db.fetchone("SELECT * FROM crash_reports WHERE signature = ?", (sig,))
        if row is None:
            crash_id = await self.db.execute(
                """INSERT INTO crash_reports (signature, platform, kind, title, message, stack, app_version,
                       first_version, os_version, device, user_id, first_seen, last_seen)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (sig, platform, kind, title, message, stack, app_version, app_version, os_version, device,
                 user_id, now, now))
            return await self.get(crash_id), True
        reopened = row["status"] == "resolved" and _version_key(app_version) > _version_key(
            row["resolved_version"] or row["app_version"])
        await self.db.execute(
            """UPDATE crash_reports SET count = count + 1, last_seen = ?, message = ?, stack = ?, app_version = ?,
                   os_version = ?, device = ?, user_id = COALESCE(?, user_id),
                   status = CASE WHEN ? THEN 'new' ELSE status END WHERE id = ?""",
            (now, message, stack or row["stack"], app_version, os_version, device, user_id, int(reopened),
             row["id"]))
        return await self.get(row["id"]), reopened

    async def get(self, crash_id: int) -> CrashReport:
        row = await self.db.fetchone("SELECT * FROM crash_reports WHERE id = ?", (crash_id,))
        if row is None:
            raise NotFoundError("Отчёт о падении не найден.")
        return CrashReport.from_row(row)

    async def list(self, *, status: str | None = None, platform: str | None = None, limit: int = 50,
                   offset: int = 0) -> tuple[list[CrashReport], int]:
        where, params = [], []
        if status:
            where.append("status = ?")
            params.append(status)
        if platform:
            where.append("platform = ?")
            params.append(platform)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        total = (await self.db.fetchone(f"SELECT COUNT(*) AS n FROM crash_reports {clause}", params))["n"]
        rows = await self.db.fetchall(
            f"SELECT * FROM crash_reports {clause} ORDER BY last_seen DESC, id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset))
        return [CrashReport.from_row(r) for r in rows], total

    async def set_status(self, crash_id: int, status: str) -> CrashReport:
        if status not in STATUSES:
            raise InvalidCrash("Статус: new, resolved или ignored.")
        crash = await self.get(crash_id)
        await self.db.execute("UPDATE crash_reports SET status = ?, resolved_version = ? WHERE id = ?",
                              (status, crash.app_version if status == "resolved" else None, crash_id))
        return await self.get(crash_id)

    async def recent_new(self, since: datetime) -> list[CrashReport]:
        rows = await self.db.fetchall(
            "SELECT * FROM crash_reports WHERE status = 'new' AND last_seen >= ? ORDER BY count DESC, id LIMIT 100",
            (since.isoformat(),))
        return [CrashReport.from_row(r) for r in rows]

    async def prune(self) -> int:
        """Хранение: группы, которые не повторялись RETENTION_DAYS, и всё сверх MAX_GROUPS."""
        deadline = (self.clock.now() - timedelta(days=RETENTION_DAYS)).isoformat()
        removed = await self.db.execute_rowcount("DELETE FROM crash_reports WHERE last_seen < ?", (deadline,))
        removed += await self.db.execute_rowcount(
            "DELETE FROM crash_reports WHERE id NOT IN (SELECT id FROM crash_reports ORDER BY last_seen DESC LIMIT ?)",
            (MAX_GROUPS,))
        return removed
