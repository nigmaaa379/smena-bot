"""Локальный API для разработки iOS-приложения и интеграционных тестов. НЕ для продакшена.

    python scripts/dev_api.py --port 8080 --auto-approve-as 100

Поднимает API на 127.0.0.1 с демо-данными. Вход через Telegram эмулируется: каждый новый вход
автоматически подтверждается от имени --auto-approve-as (без него — подтверждать некому)."""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from smena_bot.api.app import create_app, start_api  # noqa: E402
from smena_bot.clock import Clock  # noqa: E402
from smena_bot.config import Settings  # noqa: E402
from smena_bot.db import Database  # noqa: E402
from smena_bot.services.container import Services  # noqa: E402
from smena_bot.services.companies import CompanyDraft  # noqa: E402
from smena_bot.services.shifts import ShiftDraft  # noqa: E402
from smena_bot.services.validation import with_account_key  # noqa: E402

log = logging.getLogger("dev_api")

WORKER, EMPLOYER, ADMIN = 100, 200, 999
SHIFTS = [
    ("Сборщик заказов", "warehouse", "Симферополь", "ул. Киевская, 1", (44.952, 34.102), 26, 8, 2800, 4),
    ("Официант на банкет", "food", "Симферополь", "ул. Пушкина, 5", (44.948, 34.100), 30, 6, 3200, 2),
    ("Горничная", "hospitality", "Ялта", "ул. Набережная, 12", (44.495, 34.166), 50, 8, 3000, 3),
    ("Грузчик", "warehouse", "Мариуполь", "пр. Мира, 40", (47.097, 37.543), 28, 10, 3500, 5),
    ("Промоутер", "promo", "Донецк", "б-р Пушкина, 2", (48.015, 37.802), 74, 4, 1600, 6),
]


async def seed(services: Services) -> None:
    users = services.users
    await users.register_worker(WORKER, full_name="Иван Петров", birth_date="05.03.2001",
                                phone="+79781234567", city="Симферополь", inn="500100732259")
    await services.tax.check(WORKER)
    company = await services.companies.prepare(CompanyDraft.from_mapping({
        "inn": "7707083893", "signatory_name": "Анна Смирнова", "signatory_position": "Генеральный директор",
        "signatory_basis": "charter", "bik": "044525225",
        "account": with_account_key("044525225", "40702810000000012345"), "doc_email": "docs@romashka.ru"}))
    await users.register_employer(EMPLOYER, contact_name="Анна Смирнова", phone="+79787654321",
                                  city="Симферополь", company=company)
    await users.verify_employer(EMPLOYER)
    await users.set_payout_bank(WORKER, "Сбербанк")
    base = services.clock.now().replace(minute=0, second=0) + timedelta(hours=1)
    for title, category, city, address, (lat, lon), in_hours, hours, pay, slots in SHIFTS:
        start = base + timedelta(hours=in_hours)
        shift = await services.shifts.create(EMPLOYER, ShiftDraft(
            title=title, category=category, city=city, address=address, lat=lat, lon=lon,
            starts_at=start, ends_at=start + timedelta(hours=hours), pay=pay, slots=slots,
            description="Демо-смена для разработки приложения."))
        if services.escrow.enabled:
            await services.escrow.start_funding(EMPLOYER, shift.id)  # фейковая оплата проходит сразу


async def auto_approve(services: Services, telegram_id: int) -> None:
    while True:
        rows = await services.db.fetchall("SELECT id FROM app_logins WHERE status = 'pending'")
        for row in rows:
            if await services.auth.approve(row["id"], telegram_id):
                log.info("dev: login approved as %s", telegram_id)
        await asyncio.sleep(0.3)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--host", default="127.0.0.1",
                        help="0.0.0.0 — чтобы iPhone в той же Wi-Fi-сети достучался до Mac (только для разработки)")
    parser.add_argument("--db", default=":memory:")
    parser.add_argument("--auto-approve-as", type=int, default=None)
    parser.add_argument("--no-seed", action="store_true")
    parser.add_argument("--no-escrow", action="store_true", help="без безопасной сделки (выплаты вручную)")
    parser.add_argument("--public-url", default=None,
                        help="адрес API, который видит телефон (для возврата из Яндекс/VK), по умолчанию http://localhost:<port>")
    parser.add_argument("--code", default="111111", help="код подтверждения для почты и SMS")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = Settings(bot_token="dev", db_path=args.db, admin_ids=frozenset({ADMIN}), api_rate_limit=10_000,
                        api_login_rate_limit=1_000, payment_provider="" if args.no_escrow else "fake",
                        email_sender="fake", sms_sender="fake", dev_fixed_code=args.code, otp_resend_s=5,
                        oauth_fake=1, apple_fake=1, npd_check="fake", registry_fake=1,
                        public_url=args.public_url or f"http://localhost:{args.port}")
    db = Database(args.db)
    await db.connect()
    services = Services.build(db, Clock(settings.timezone), settings)
    if not args.no_seed:
        await seed(services)
    runner = await start_api(create_app(services, bot_username="smena_dev_bot"), args.host, args.port)
    print(f"READY http://{args.host}:{args.port}", flush=True)
    try:
        if args.auto_approve_as is not None:
            await auto_approve(services, args.auto_approve_as)
        else:
            await asyncio.Event().wait()
    finally:
        await runner.cleanup()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
