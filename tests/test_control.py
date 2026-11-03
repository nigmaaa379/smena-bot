"""Центр контроля: проверки, жизненный цикл находок, метрики."""
from datetime import timedelta

import pytest

from smena_bot.services.control import RULES, ControlService, digest_text, find_contacts
from tests.conftest import NOW
from tests.factories import make_employer, make_shift, make_worker

WORKER, EMPLOYER = 100, 200


async def add_user(db, user_id, role="worker", *, phone="", inn="", name="Тест", **kw):
    cols = dict(id=user_id, role=role, full_name=name, phone=phone or f"+7978{user_id:07d}", region="Крым", city="Симферополь",
                inn=inn or str(500000000000 + user_id), consent_at=NOW.isoformat(), created_at=NOW.isoformat(),
                tax_status="confirmed", tax_checked_at=NOW.isoformat())
    if role == "employer":
        cols.update(company_name=kw.pop("company_name", f"ООО Компания {user_id}"), verified=1)
    cols.update(kw)
    await db.execute(f"INSERT INTO users ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                     tuple(cols.values()))


async def add_shift(db, employer_id, start, *, hours=8, pay=2500, slots=1, description="", status="open"):
    return await db.execute(
        """INSERT INTO shifts (employer_id, title, category, region, city, address, lat, lon, starts_at, ends_at,
               pay, slots, description, status, created_at) VALUES (?, 'Грузчик', 'warehouse', 'Крым',
               'Симферополь', 'ул. Киевская, 1', 44.9, 34.1, ?, ?, ?, ?, ?, ?, ?)""",
        (employer_id, start.isoformat(), (start + timedelta(hours=hours)).isoformat(), pay, slots, description,
         status, (start - timedelta(days=2)).isoformat()))


async def add_booking(db, shift_id, worker_id, status="completed", *, created=None, checkin=None, checkout=None):
    return await db.execute(
        "INSERT INTO bookings (shift_id, worker_id, status, created_at, checkin_at, checkout_at) VALUES (?, ?, ?, ?, ?, ?)",
        (shift_id, worker_id, status, (created or NOW - timedelta(days=60)).isoformat(),
         checkin and checkin.isoformat(), checkout and checkout.isoformat()))


async def add_contract(db, booking_id):
    await db.execute(
        """INSERT INTO documents (kind, number, title, status, booking_id, content, content_hash, created_at, updated_at)
           VALUES ('contract', ?, 'Договор', 'signed', ?, '{}', 'x', ?, ?)""",
        (f"Д-{booking_id:06d}", booking_id, NOW.isoformat(), NOW.isoformat()))


async def work(db, employer_id, worker_id, start, *, hours=8, pay=2500, status="completed", payout=True):
    """Отработанная смена с договором и начислением — «чистые» данные без нарушений."""
    shift_id = await add_shift(db, employer_id, start, hours=hours, pay=pay)
    booking_id = await add_booking(db, shift_id, worker_id, status, created=start - timedelta(days=1))
    await add_contract(db, booking_id)
    if status == "completed" and payout:
        await db.execute("INSERT INTO payouts (booking_id, worker_id, amount, status, created_at, paid_at) "
                         "VALUES (?, ?, ?, 'paid', ?, ?)", (booking_id, worker_id, pay, start.isoformat(),
                                                             start.isoformat()))
    return shift_id, booking_id


@pytest.fixture
def control(db, clock):
    return ControlService(db, clock)


async def codes(control, status="open"):
    items, _ = await control.list_findings(status=status, limit=500)
    return {(f["code"], f["severity"]) for f in items}


async def by_code(control, code, status="open"):
    items, _ = await control.list_findings(status=status, code=code, limit=500)
    return items


def test_every_rule_has_a_check(control):
    assert len(RULES) == len({r.code for r in RULES}) == len(control.checks)


def test_contacts_detection():
    assert find_contacts("Звоните +7 978 123-45-67") == ["телефон", "мессенджер"]
    assert "телефон" in find_contacts("тел. 89781234567")
    assert "ник в мессенджере" in find_contacts("пишите @ivan_boss")
    assert "ссылка на мессенджер" in find_contacts("https://t.me/romashka_hr")
    assert "e-mail" in find_contacts("hr@romashka.ru")
    assert find_contacts("Сборщик заказов, 8 часов, ул. Киевская 1, оплата 2500 ₽") == []


async def test_clean_flow_has_no_findings(services, clock):
    """Обычная смена через сервисы: запись → отметка → подтверждение. Ложных тревог быть не должно."""
    await make_employer(services)
    await make_worker(services, user_id=WORKER)
    shift = await make_shift(services, start=NOW + timedelta(days=1), slots=1)
    booking = await services.bookings.book(WORKER, shift.id)
    clock.set(shift.starts_at)
    await services.attendance.check_in_by_code(WORKER, booking.id, shift.checkin_code)
    clock.set(shift.ends_at + timedelta(minutes=5))
    await services.attendance.confirm(EMPLOYER, booking.id)
    clock.set(shift.ends_at + timedelta(hours=1))
    report = await services.control.run()
    assert report.failed == ()
    assert await codes(services.control) == set()
    kpis = {k["key"]: k for k in await services.control.kpis()}
    assert kpis["completed"]["value"] == 1 and kpis["fill_rate"]["value"] == 100.0


async def test_pair_hours_warning_then_critical(db, control, clock):
    await add_user(db, EMPLOYER, "employer")
    await add_user(db, WORKER)
    for day in range(2, 8):     # 6 смен × 8 ч = 48 ч — предупреждение
        await work(db, EMPLOYER, WORKER, NOW + timedelta(days=day), status="booked")
    await control.run()
    [f] = await by_code(control, "pair_hours")
    assert f["severity"] == "warning" and "48.0 ч" in f["title"]
    assert {u["id"] for u in f["users"]} == {WORKER, EMPLOYER}
    await work(db, EMPLOYER, WORKER, NOW + timedelta(days=9), status="booked")
    await work(db, EMPLOYER, WORKER, NOW + timedelta(days=10), status="booked")
    await control.run()
    [f] = await by_code(control, "pair_hours")
    assert f["severity"] == "critical" and "64.0 ч" in f["title"]


async def test_streak_dependence_and_regular(db, control, clock):
    await add_user(db, EMPLOYER, "employer")
    await add_user(db, WORKER)
    for months_ago in range(0, 5):
        for n in range(4):
            await work(db, EMPLOYER, WORKER, NOW - timedelta(days=30 * months_ago + n + 1))
    await control.run()
    [streak] = await by_code(control, "pair_streak")
    assert "мес. подряд" in streak["title"]
    [dep] = await by_code(control, "dependence")
    assert "100% дохода" in dep["title"]
    assert await by_code(control, "regular_pair") == []   # 4 смены за 30 дней — не полная занятость


async def test_tax_and_minor(db, control):
    await add_user(db, EMPLOYER, "employer")
    await add_user(db, WORKER, tax_status="not_registered")
    await add_user(db, 101, birth_date=(NOW.date() - timedelta(days=365 * 17)).isoformat())
    await add_user(db, 102, tax_checked_at=(NOW - timedelta(days=60)).isoformat())
    for worker in (WORKER, 102):
        await work(db, EMPLOYER, worker, NOW + timedelta(days=2 + worker % 3), status="booked")
    await control.run()
    found = await codes(control)
    assert ("tax_booked", "critical") in found
    assert ("minor", "critical") in found
    assert ("tax_stale", "warning") in found


async def test_contract_and_payout_problems(db, control):
    await add_user(db, EMPLOYER, "employer")
    await add_user(db, WORKER)
    shift_id = await add_shift(db, EMPLOYER, NOW - timedelta(days=5), pay=2000)
    booking_id = await add_booking(db, shift_id, WORKER, "completed")
    await control.run()
    found = await codes(control)
    assert ("contract_missing", "critical") in found and ("payout_missing", "critical") in found
    await db.execute("INSERT INTO payouts (booking_id, worker_id, amount, created_at) VALUES (?, ?, 2500, ?)",
                     (booking_id, WORKER, (NOW - timedelta(days=4)).isoformat()))
    await control.run()
    found = await codes(control)
    assert ("payout_missing", "critical") not in found
    assert ("payout_over_pay", "critical") in found and ("payout_stuck", "warning") in found


async def test_resolved_dispute_without_payout_is_fine(db, control):
    await add_user(db, EMPLOYER, "employer")
    await add_user(db, WORKER)
    shift_id, booking_id = await work(db, EMPLOYER, WORKER, NOW - timedelta(days=5), payout=False)
    await db.execute("""INSERT INTO disputes (booking_id, opened_by, opened_role, reason, status, worker_amount,
                            created_at) VALUES (?, ?, 'employer', 'no_show', 'resolved', 0, ?)""",
                     (booking_id, EMPLOYER, NOW.isoformat()))
    await control.run()
    assert await by_code(control, "payout_missing") == []


async def test_money_checks(db, control):
    await add_user(db, EMPLOYER, "employer")
    await add_user(db, WORKER)
    await db.execute("INSERT INTO balances (user_id, available, updated_at) VALUES (?, 5000, ?)",
                     (EMPLOYER, NOW.isoformat()))
    await db.execute("INSERT INTO balance_entries (user_id, amount, kind, created_at) VALUES (?, 3000, 'topup', ?)",
                     (EMPLOYER, NOW.isoformat()))
    await db.execute("INSERT INTO topups (user_id, amount, status, number, created_at) VALUES (?, 10000, 'awaiting', "
                     "'С-1', ?)", (EMPLOYER, (NOW - timedelta(days=5)).isoformat()))
    shift_id, booking_id = await work(db, EMPLOYER, WORKER, NOW - timedelta(days=10))
    await db.execute("""INSERT INTO escrow_deposits (shift_id, employer_id, amount, status, provider, created_at)
                        VALUES (?, ?, 2500, 'succeeded', 'fake', ?)""", (shift_id, EMPLOYER, NOW.isoformat()))
    await db.execute("""INSERT INTO disputes (booking_id, opened_by, opened_role, reason, created_at)
                        VALUES (?, ?, 'worker', 'not_paid', ?)""", (booking_id, WORKER,
                                                                     (NOW - timedelta(days=8)).isoformat()))
    await control.run()
    found = await codes(control)
    assert {("balance_mismatch", "critical"), ("topup_waiting", "info"), ("deposit_unsettled", "warning"),
            ("dispute_open", "critical")} <= found
    [mismatch] = await by_code(control, "balance_mismatch")
    assert "2 000 ₽" in mismatch["detail"]


async def test_fraud_checks(db, control):
    await add_user(db, EMPLOYER, "employer", phone="+79785550000")
    await add_user(db, WORKER, phone="+79785550000")            # телефон как у компании
    await add_user(db, 101, inn="500100732259")
    await add_user(db, 102, inn="500100732259")                 # дубль по ИНН
    for user_id in (101, 102):
        await db.execute("""INSERT INTO payment_methods (user_id, purpose, type, status, provider, title, phone,
                                created_at, updated_at) VALUES (?, 'payout', 'sbp', 'active', 'sbp', 'СБП', '+79781110000', ?, ?)""",
                         (user_id, NOW.isoformat(), NOW.isoformat()))
    start = NOW - timedelta(days=3)
    shift_id = await add_shift(db, EMPLOYER, start)
    booking_id = await add_booking(db, shift_id, WORKER, checkin=start, checkout=start + timedelta(hours=2))
    await add_contract(db, booking_id)
    await db.execute("INSERT INTO payouts (booking_id, worker_id, amount, status, created_at) VALUES (?, ?, 2500, 'paid', ?)",
                     (booking_id, WORKER, NOW.isoformat()))
    await control.run()
    found = await codes(control)
    assert {("self_dealing", "critical"), ("duplicate_worker", "critical"), ("shared_payout", "warning"),
            ("short_shift", "warning")} <= found
    [dup] = await by_code(control, "duplicate_worker")
    assert "500100732259" not in dup["detail"]          # ИНН в тексте маскируется


async def test_leakage_checks(db, control):
    await add_user(db, EMPLOYER, "employer")
    await add_user(db, WORKER)
    for n in range(4):
        await work(db, EMPLOYER, WORKER, NOW - timedelta(days=60 - n))
    for n in range(12):                                   # прошлый месяц — 12 смен у другого исполнителя
        await add_user(db, 300 + n)
        await work(db, EMPLOYER, 300 + n, NOW - timedelta(days=45 - n))
    for n in range(3):                                    # компания публикует смены дальше, без постоянного
        await add_shift(db, EMPLOYER, NOW - timedelta(days=10 - n))
    await add_shift(db, EMPLOYER, NOW + timedelta(days=3), description="Вопросы — в WhatsApp 8 978 123 45 67")
    await control.run()
    found = await codes(control)
    assert ("pair_gone", "warning") in found
    assert ("employer_drop", "warning") in found
    [contacts] = await by_code(control, "contacts_in_shift")
    assert "телефон" in contacts["title"] and "8 978" not in contacts["detail"]


async def test_ops_and_quality(db, control):
    await add_user(db, EMPLOYER, "employer", verified=0, created_at=(NOW - timedelta(days=2)).isoformat())
    await db.execute("""INSERT INTO companies (user_id, legal_form, inn, ogrn, full_name, short_name, source,
                            signatory_name, signatory_position, signatory_basis, bik, bank_name, account,
                            corr_account, doc_email, created_at, updated_at)
                        VALUES (?, 'ooo', '7707083893', '1027700132195', 'ООО Р', 'ООО Р', 'manual', 'А', 'Д',
                                'charter', '044525225', 'Банк', '1', '2', 'a@b.ru', ?, ?)""",
                     (EMPLOYER, NOW.isoformat(), NOW.isoformat()))
    await add_user(db, WORKER, rating_sum=10, rating_count=5)
    await db.execute("INSERT INTO support_tickets (user_id, subject, status, created_at, updated_at) "
                     "VALUES (?, 'Где деньги', 'open', ?, ?)", (WORKER, NOW.isoformat(),
                                                                 (NOW - timedelta(days=2)).isoformat()))
    await add_shift(db, EMPLOYER, NOW + timedelta(hours=5), slots=3)
    for n in range(2):
        await add_booking(db, await add_shift(db, EMPLOYER, NOW - timedelta(days=n + 1)), WORKER, "no_show")
    await control.run()
    found = await codes(control)
    assert {("employer_pending", "warning"), ("support_unanswered", "warning"), ("unfilled_soon", "warning"),
            ("unreliable_worker", "warning"), ("low_rating", "warning")} <= found


async def test_lifecycle_resolve_ignore_reopen(db, control, clock):
    await add_user(db, EMPLOYER, "employer")
    await add_user(db, WORKER)
    await db.execute("INSERT INTO balances (user_id, available, updated_at) VALUES (?, 100, ?)",
                     (EMPLOYER, NOW.isoformat()))
    report = await control.run()
    assert report.new == 1
    [f] = await by_code(control, "balance_mismatch")
    assert [x["id"] for x in await control.unnotified()] == [f["id"]]
    await control.mark_notified([f["id"]])
    assert await control.unnotified() == []
    assert (await control.run()).new == 0                # та же проблема — не новая

    await control.set_status(999, f["id"], "resolved", "поправил")   # закрыли, а условие осталось
    assert (await control.run()).new == 1
    [again] = await by_code(control, "balance_mismatch")
    assert again["id"] == f["id"] and again["resolved_by"] is None
    assert len(await control.unnotified()) == 1          # снова уйдёт в дайджест

    await control.set_status(999, f["id"], "ignored", "знаем, это тест")
    await control.run()
    assert await by_code(control, "balance_mismatch") == []
    [ignored] = await by_code(control, "balance_mismatch", status="ignored")
    assert ignored["note"] == "знаем, это тест"

    await db.execute("INSERT INTO balance_entries (user_id, amount, kind, created_at) VALUES (?, 100, 'topup', ?)",
                     (EMPLOYER, NOW.isoformat()))
    report = await control.run()
    assert report.resolved == 1
    [closed] = await by_code(control, "balance_mismatch", status="resolved")
    assert closed["resolved_at"] is not None
    assert (await control.summary())["open"] == 0


async def test_ignored_reopens_on_escalation(db, control, clock):
    await add_user(db, EMPLOYER, "employer")
    await add_user(db, WORKER)
    shift_id = await add_shift(db, EMPLOYER, NOW - timedelta(days=10))
    booking_id = await add_booking(db, shift_id, WORKER)
    await db.execute("""INSERT INTO disputes (booking_id, opened_by, opened_role, reason, created_at)
                        VALUES (?, ?, 'worker', 'other', ?)""", (booking_id, WORKER, (NOW - timedelta(days=4)).isoformat()))
    await control.run()
    [f] = await by_code(control, "dispute_open")
    assert f["severity"] == "warning"
    await control.set_status(999, f["id"], "ignored")
    clock.advance(timedelta(days=4))                       # спор висит > 7 дней — стал критичным
    assert (await control.run()).new >= 1
    [f] = await by_code(control, "dispute_open")
    assert f["severity"] == "critical"


async def test_failed_check_keeps_findings_open(db, control, monkeypatch):
    await add_user(db, EMPLOYER, "employer")
    await db.execute("INSERT INTO balances (user_id, available, updated_at) VALUES (?, 100, ?)",
                     (EMPLOYER, NOW.isoformat()))
    await control.run()
    await db.execute("INSERT INTO balance_entries (user_id, amount, kind, created_at) VALUES (?, 100, 'topup', ?)",
                     (EMPLOYER, NOW.isoformat()))

    async def broken(now):
        raise RuntimeError("boom")

    monkeypatch.setitem(control.checks, "balance_mismatch", broken)
    report = await control.run()
    assert report.failed == ("balance_mismatch",)
    assert len(await by_code(control, "balance_mismatch")) == 1   # не знаем ≠ исправлено
    assert (await control.last_run())["failed"] == ["balance_mismatch"]


async def test_set_status_validation(db, control):
    from smena_bot.services.errors import ConflictError, NotFoundError

    with pytest.raises(NotFoundError):
        await control.set_status(999, 12345, "resolved")
    await add_user(db, EMPLOYER, "employer")
    await db.execute("INSERT INTO balances (user_id, available, updated_at) VALUES (?, 1, ?)", (EMPLOYER, NOW.isoformat()))
    await control.run()
    [f] = await by_code(control, "balance_mismatch")
    with pytest.raises(ConflictError):
        await control.set_status(999, f["id"], "open")


async def test_digest_text(db, control):
    await add_user(db, EMPLOYER, "employer", company_name="ООО <Ромашка>")
    await db.execute("INSERT INTO balances (user_id, available, updated_at) VALUES (?, 1, ?)", (EMPLOYER, NOW.isoformat()))
    await control.run()
    text = digest_text(await control.unnotified(), await control.summary(), more=2, base_url="https://api.test/")
    assert "Центр контроля" in text and "🔴" in text and "&lt;Ромашка&gt;" in text
    assert "…и ещё 2" in text and "https://api.test/admin" in text
