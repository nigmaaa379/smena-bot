import csv
import io
from datetime import timedelta

import pytest

from smena_bot.services.errors import DomainError
from smena_bot.services.payouts import csv_safe
from smena_bot.services.validation import clean_bank_name
from tests.conftest import NOW
from tests.factories import SIMF, make_employer, make_shift, make_worker

ADMIN = 999


async def complete_shift(services, clock, worker_id=1, *, start=None, pay=2500, title="Сборщик заказов"):
    start = start or NOW + timedelta(days=1)
    shift = await make_shift(services, start=start, pay=pay, title=title)
    booking = await services.bookings.book(worker_id, shift.id)
    clock.set(start)
    await services.attendance.check_in_by_location(worker_id, booking.id, *SIMF)
    await services.attendance.confirm(200, booking.id)
    clock.set(NOW)
    return booking


@pytest.fixture
async def world(services):
    await make_employer(services)
    await make_worker(services, user_id=1)


async def test_earnings_empty(services, world):
    e = await services.payouts.earnings(1)
    assert (e.pending, e.paid, e.month, e.completed, e.recent) == (0, 0, 0, 0, [])


async def test_earnings_totals_and_mark_paid(services, clock, world):
    b1 = await complete_shift(services, clock, pay=2500)
    await complete_shift(services, clock, start=NOW + timedelta(days=2), pay=3000, title="Грузчик")
    e = await services.payouts.earnings(1)
    assert (e.pending, e.paid, e.completed) == (5500, 0, 2)
    assert [v.shift.title for v in e.recent] == ["Грузчик", "Сборщик заказов"]
    assert await services.payouts.pending_summary() == (2, 5500)

    payout = (await services.payouts.list_pending())[-1]
    assert payout.payout.booking_id == b1.id
    view = await services.payouts.mark_paid(ADMIN, payout.payout.id)
    assert view.payout.status == "paid" and view.payout.paid_by == ADMIN and view.payout.paid_at == NOW
    e = await services.payouts.earnings(1)
    assert (e.pending, e.paid) == (3000, 2500)


async def test_mark_paid_only_admin_and_once(services, clock, world):
    await complete_shift(services, clock)
    pid = (await services.payouts.list_pending())[0].payout.id
    with pytest.raises(DomainError, match="прав"):
        await services.payouts.mark_paid(1, pid)
    await services.payouts.mark_paid(ADMIN, pid)
    with pytest.raises(DomainError, match="уже отмечена"):
        await services.payouts.mark_paid(ADMIN, pid)
    with pytest.raises(DomainError, match="не найдена"):
        await services.payouts.mark_paid(ADMIN, 12345)


async def test_month_total_excludes_previous_month(services, clock, world):
    await complete_shift(services, clock)
    clock.set(NOW + timedelta(days=31))  # июль
    e = await services.payouts.earnings(1)
    assert (e.month, e.pending) == (0, 2500)


async def test_payout_bank_validation(services, world):
    user = await services.users.set_payout_bank(1, "  РНКБ  ")
    assert user.payout_bank == "РНКБ"
    for bad in ("Б", "<script>", "2200 1234 5678 9012", "=HYPERLINK()"):
        with pytest.raises(DomainError):
            clean_bank_name(bad)
    assert clean_bank_name("ПСБ (Промсвязьбанк)") == "ПСБ (Промсвязьбанк)"


async def test_bank_not_set_for_employer(services, world):
    await services.users.set_payout_bank(200, "РНКБ")
    assert (await services.users.get(200)).payout_bank is None


def test_csv_safe():
    assert csv_safe("=1+1") == "'=1+1"
    assert csv_safe("+79781234567") == "'+79781234567"
    assert csv_safe("Иван") == "Иван"
    assert csv_safe(None) == "" and csv_safe(2500) == "2500"


async def test_export_csv(services, clock, world):
    await services.users.set_payout_bank(1, "Генбанк")
    await complete_shift(services, clock, title="=cmd|' /C calc'!A0")
    with pytest.raises(DomainError):
        await services.payouts.export_pending_csv(1)
    data, count = await services.payouts.export_pending_csv(ADMIN)
    assert count == 1 and data.startswith("\ufeff".encode())
    rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig")), delimiter=";"))
    assert rows[0][0] == "ID выплаты" and len(rows) == 2
    assert rows[1][3].startswith("'=")  # формула обезврежена
    assert rows[1][7] == "Генбанк" and rows[1][8] == "2500"


async def test_history_survives_account_deletion(services, clock, world):
    await complete_shift(services, clock)
    pid = (await services.payouts.list_pending())[0].payout.id
    with pytest.raises(DomainError, match="невыплаченные"):
        await services.users.delete_account(1)
    await services.payouts.mark_paid(ADMIN, pid)
    await services.users.set_payout_bank(1, "РНКБ")
    await services.users.delete_account(1)
    view = await services.payouts.get(pid)
    assert view.worker.full_name == "Удалённый пользователь" and view.worker.payout_bank is None
