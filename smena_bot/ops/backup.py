"""Резервные копии SQLite.

    python -m smena_bot.ops.backup            # одна копия
    python -m smena_bot.ops.backup --loop     # копия раз в BACKUP_INTERVAL_H часов (сервис в docker-compose)

Копия снимается через backup API SQLite — безопасно при работающем боте (WAL).
Каждая копия проверяется `PRAGMA integrity_check`, сжимается gzip; хранятся последние BACKUP_KEEP.
"""
from __future__ import annotations

import argparse
import gzip
import logging
import os
import shutil
import sqlite3
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("smena_bot.backup")

PREFIX = "smena-"
SUFFIX = ".db.gz"


class BackupError(RuntimeError):
    pass


def make_backup(db_path: str | os.PathLike, out_dir: str | os.PathLike, *, keep: int = 14,
                now: datetime | None = None) -> Path:
    db_path, out_dir = Path(db_path), Path(out_dir)
    if not db_path.exists():
        raise BackupError(f"база не найдена: {db_path}")
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d-%H%M%S")
    target = out_dir / f"{PREFIX}{stamp}{SUFFIX}"
    with tempfile.TemporaryDirectory(dir=out_dir) as tmp:
        raw = Path(tmp) / "copy.db"
        src = sqlite3.connect(db_path)
        dst = sqlite3.connect(raw)
        try:
            src.backup(dst)
            status = dst.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            dst.close()
            src.close()
        if status != "ok":
            raise BackupError(f"копия повреждена: {status}")
        partial = Path(tmp) / "copy.db.gz"
        with raw.open("rb") as fin, gzip.open(partial, "wb", compresslevel=6) as fout:
            shutil.copyfileobj(fin, fout)
        partial.replace(target)
    rotate(out_dir, keep)
    return target


def rotate(out_dir: Path, keep: int) -> list[Path]:
    copies = sorted(p for p in out_dir.glob(f"{PREFIX}*{SUFFIX}") if p.is_file())
    removed = copies[:-keep] if keep > 0 else []
    for p in removed:
        p.unlink()
    return removed


def restore(archive: str | os.PathLike, db_path: str | os.PathLike) -> None:
    """Распаковать копию в db_path. Бот в этот момент должен быть остановлен."""
    db_path = Path(db_path)
    tmp = db_path.with_suffix(".restore")
    with gzip.open(archive, "rb") as fin, tmp.open("wb") as fout:
        shutil.copyfileobj(fin, fout)
    conn = sqlite3.connect(tmp)
    try:
        status = conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()
    if status != "ok":
        tmp.unlink()
        raise BackupError(f"архив повреждён: {status}")
    for side in (db_path.with_name(db_path.name + "-wal"), db_path.with_name(db_path.name + "-shm")):
        side.unlink(missing_ok=True)
    tmp.replace(db_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Резервные копии базы smena-bot")
    parser.add_argument("--loop", action="store_true", help="делать копии по расписанию")
    parser.add_argument("--restore", metavar="ARCHIVE", help="восстановить базу из архива")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    db_path = os.getenv("DB_PATH", "smena.db")
    out_dir = os.getenv("BACKUP_DIR", "backups")
    keep = int(os.getenv("BACKUP_KEEP", "14"))
    interval = float(os.getenv("BACKUP_INTERVAL_H", "24")) * 3600
    if args.restore:
        restore(args.restore, db_path)
        log.info("restored %s -> %s", args.restore, db_path)
        return 0
    while True:
        try:
            log.info("backup saved: %s", make_backup(db_path, out_dir, keep=keep))
        except Exception:
            log.exception("backup failed")
            if not args.loop:
                return 1
        if not args.loop:
            return 0
        time.sleep(interval)


if __name__ == "__main__":
    raise SystemExit(main())
