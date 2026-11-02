"""Эксплуатация: резервные копии, оповещения об ошибках, ссылки на документы."""
import asyncio
import gzip
import logging
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from smena_bot.config import Settings
from smena_bot.ops import backup
from smena_bot.ops.alerts import AlertHandler

WORKER = 100


def _make_db(path):
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
    conn.executemany("INSERT INTO t (name) VALUES (?)", [("a",), ("b",)])
    conn.commit()
    return conn


def test_backup_is_consistent_compressed_and_rotated(tmp_path):
    db = tmp_path / "smena.db"
    live = _make_db(db)  # бот держит соединение открытым — копия всё равно снимается
    out = tmp_path / "backups"
    start = datetime(2026, 11, 1, 3, 0, tzinfo=timezone.utc)
    made = [backup.make_backup(db, out, keep=3, now=start + timedelta(days=i)) for i in range(5)]
    live.close()
    left = sorted(p.name for p in out.iterdir())
    assert left == [p.name for p in made[-3:]]
    assert left[0] == "smena-20261103-030000.db.gz"
    raw = gzip.decompress(made[-1].read_bytes())
    assert raw.startswith(b"SQLite format 3")


def test_restore_replaces_database(tmp_path):
    db = tmp_path / "smena.db"
    _make_db(db).close()
    archive = backup.make_backup(db, tmp_path / "b")
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM t")
    conn.commit()
    conn.close()
    backup.restore(archive, db)
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT count(*) FROM t").fetchone()[0] == 2
    conn.close()


def test_backup_of_missing_db_fails(tmp_path):
    with pytest.raises(backup.BackupError):
        backup.make_backup(tmp_path / "nope.db", tmp_path / "b")


def test_backup_cli_single_run(tmp_path, monkeypatch):
    db = tmp_path / "smena.db"
    _make_db(db).close()
    monkeypatch.setenv("DB_PATH", str(db))
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path / "b"))
    assert backup.main([]) == 0
    assert len(list((tmp_path / "b").glob("smena-*.db.gz"))) == 1
    monkeypatch.setenv("DB_PATH", str(tmp_path / "missing.db"))
    assert backup.main([]) == 1


async def test_alerts_deduplicate_and_rate_limit():
    sent: list[str] = []

    async def send(text):
        sent.append(text)

    now = [0.0]
    handler = AlertHandler(send, asyncio.get_running_loop(), repeat_after_s=600, max_per_hour=3,
                           clock=lambda: now[0])
    log = logging.getLogger("smena_bot.test_alerts")
    log.addHandler(handler)
    log.propagate = False
    try:
        try:
            raise ValueError("boom <b>")
        except ValueError:
            log.exception("payout %s failed", 7)
        log.exception("payout %s failed", 8)          # та же ошибка — не повторяем
        log.warning("not an alert")                     # ниже ERROR
        log.error("db is locked")
        log.error("another")
        log.error("over the limit")                     # лимит 3 в час
        now[0] = 601
        log.error("payout %s failed", 9)               # окно прошло, но лимит в час ещё исчерпан
        now[0] = 3700
        log.error("payout %s failed", 10)
        await asyncio.sleep(0)
        await handler.drain()
    finally:
        log.removeHandler(handler)
        log.propagate = True
    assert len(sent) == 4
    assert "payout 7 failed" in sent[0] and "ValueError: boom &lt;b&gt;" in sent[0]
    assert "<pre>" in sent[0] and "🚨 <b>ERROR</b>" in sent[0]
    assert "payout 10 failed" in sent[3]


async def test_alert_delivery_failure_is_swallowed():
    async def send(text):
        raise RuntimeError("telegram down")

    handler = AlertHandler(send, asyncio.get_running_loop())
    log = logging.getLogger("smena_bot.test_alerts_fail")
    log.addHandler(handler)
    log.propagate = False
    try:
        log.error("x")
        await asyncio.sleep(0)
        await handler.drain()
    finally:
        log.removeHandler(handler)
        log.propagate = True


def test_alert_text_is_truncated():
    record = logging.LogRecord("smena_bot", logging.ERROR, __file__, 1, "x" * 5000, None, None)
    assert len(AlertHandler.render(record)) <= 3500


def test_legal_settings_from_env(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "1:x")
    monkeypatch.setenv("PRIVACY_URL", "https://example.ru/p")
    monkeypatch.setenv("SUPPORT_CONTACT", "help@example.ru")
    monkeypatch.setenv("ERROR_ALERTS", "0")
    s = Settings.from_env()
    assert s.privacy_url == "https://example.ru/p"
    assert s.terms_url == "https://api.nasmenu.ru/legal/terms"
    assert s.support_contact == "help@example.ru" and s.error_alerts == 0


async def test_meta_exposes_legal_links(api, settings):
    _, body, _ = await api.get("/api/v1/meta")
    legal = body["data"]["legal"]
    assert legal == {"privacy_url": settings.privacy_url, "terms_url": settings.terms_url,
                     "support": settings.support_contact}
    assert "платёжного партнёра" in body["data"]["consent_text"]


async def test_bot_consent_links_privacy_policy(harness):
    await harness.send(WORKER, "/start")
    await harness.click(WORKER, "Ищу подработку")
    text = harness.last_text(WORKER)
    assert harness.services.settings.privacy_url in text and "{privacy_url}" not in text
