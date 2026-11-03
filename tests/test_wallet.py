"""Кошелёк: способы оплаты и выплат, баланс компании, пополнение по счёту, история операций."""
from datetime import timedelta
from urllib.parse import urlparse

import pytest

from smena_bot.services.wallet import payout_destination
from tests import escrow_helpers
from tests.conftest import NOW
from tests.escrow_helpers import ADMIN, funded_shift
from tests.factories import COMPANY_INN, SIMF, make_employer, make_shift, make_worker

provider, services, settings = escrow_helpers.provider, escrow_helpers.services, escrow_helpers.settings

EMPLOYER, WORKER, OTHER = 200, 100, 201
START = NOW + timedelta(days=1)


@pytest.fixture
async def world(api):
    services = api.context.services
    await make_employer(services, user_id=EMPLOYER)
    await make_employer(services, user_id=OTHER, inn="7728168971")
    await make_worker(services, user_id=WORKER)
    tokens = {uid: await api.login(uid) for uid in (EMPLOYER, OTHER, WORKER, ADMIN)}
    return api, services, tokens


async def work_and_confirm(services, provider, clock, pay=3000):
    shift = await funded_shift(services, provider, start=START, pay=pay, slots=1)
    booking = await services.bookings.book(WORKER, shift.id)
    clock.set(START)
    await services.attendance.check_in_by_location(WORKER, booking.id, *SIMF)
    clock.set(START + timedelta(hours=8))
    await services.attendance.check_out(WORKER, booking.id)
    await services.attendance.confirm(EMPLOYER, booking.id)
    return shift


async def wallet(api, token):
    status, body, _ = await api.get("/api/v1/wallet", token=token)
    assert status == 200, body
    return body["data"]


async def test_meta_describes_wallet(world):
    api, _, _ = world
    _, body, _ = await api.get("/api/v1/meta")
    assert body["data"]["wallet"] == {"cards": True, "topups": True, "topup_min": 1000, "sbp": True}


async def test_worker_adds_sbp_and_payout_goes_there(world, provider, clock):
    api, services, tokens = world
    assert (await wallet(api, tokens[WORKER]))["payout_methods"] == []
    status, body, _ = await api.post("/api/v1/wallet/payout-methods/sbp",
                                     {"phone": "8 (978) 000-11-22", "bank": "т-банк"}, token=tokens[WORKER])
    assert status == 201, body
    method = body["data"]
    assert method["type"] == "sbp" and method["bank"] == "Т-Банк" and method["is_default"]
    assert method["phone_masked"] == "+7 978 ***-**-22" and method["title"] == "СБП · Т-Банк · +7 978 ***-**-22"
    assert "token" not in method and "phone" not in method
    status, _, _ = await api.post("/api/v1/wallet/payout-methods/sbp", {"phone": "+79780001122", "bank": "ВТБ"},
                                  token=tokens[EMPLOYER])
    assert status == 403
    status, _, _ = await api.post("/api/v1/wallet/payout-methods/sbp", {"phone": "123", "bank": "ВТБ"},
                                  token=tokens[WORKER])
    assert status == 422
    status, _, _ = await api.post("/api/v1/wallet/payout-methods/sbp",
                                  {"phone": "+79780001122", "bank": "2200 1234 5678 9012"}, token=tokens[WORKER])
    assert status == 422  # номер карты вместо банка не принимаем

    await work_and_confirm(services, provider, clock)
    assert len(await services.escrow.execute_payouts()) == 1
    request = provider.payout_requests[-1]
    assert request["phone"] == "+79780001122" and request["bank"] == "Т-Банк"
    data = await wallet(api, tokens[WORKER])
    assert data["summary"]["paid"] == 3000 and data["summary"]["pending"] == 0
    tx = data["transactions"][0]
    assert tx["kind"] == "payout" and tx["amount"] == 3000 and tx["status"] == "done"
    assert tx["status_title"] == "Выплачено" and tx["method_title"].startswith("СБП · Т-Банк")


async def test_worker_links_card_through_widget_page(world, provider, clock):
    api, services, tokens = world
    status, body, _ = await api.post("/api/v1/wallet/payout-methods/card", token=tokens[WORKER])
    assert status == 201, body
    assert body["data"]["method"]["status"] == "pending"
    url = urlparse(body["data"]["url"]).path
    assert url.startswith("/api/v1/wallet/card-form/")
    status, page, headers = await api.get(url)
    assert status == 200 and "тестовую карту" in page
    csp = headers["Content-Security-Policy"]
    assert "script-src 'nonce-" in csp and "frame-ancestors 'none'" in csp and "form-action 'none'" in csp

    status, _, _ = await api.post(url, {"payout_token": "x", "last4": "12ab"})
    assert status == 422
    card = {"payout_token": "fake-payout-abcdef12", "first6": "555555", "last4": "4477", "card_type": "MasterCard"}
    status, body, _ = await api.post(url, card)
    assert status == 200 and body["data"]["title"] == "MasterCard •• 4477"
    status, _, _ = await api.post(url, card)
    assert status == 404  # ссылка одноразовая
    status, page, _ = await api.get(url)
    assert "устарела" in page

    methods = (await wallet(api, tokens[WORKER]))["payout_methods"]
    assert [m["title"] for m in methods] == ["MasterCard •• 4477"] and methods[0]["is_default"]
    assert "fake-payout-abcdef12" not in str(methods)
    dest = await payout_destination(services.db, WORKER)
    assert dest.token == "fake-payout-abcdef12"

    await work_and_confirm(services, provider, clock)
    assert len(await services.escrow.execute_payouts()) == 1
    assert provider.payout_requests[-1]["payout_token"] == "fake-payout-abcdef12"


async def test_card_page_link_expires(world, clock):
    api, services, tokens = world
    _, body, _ = await api.post("/api/v1/wallet/payout-methods/card", token=tokens[WORKER])
    url = urlparse(body["data"]["url"]).path
    clock.set(NOW + timedelta(minutes=services.settings.card_session_ttl_min + 1))
    _, page, _ = await api.get(url)
    assert "устарела" in page
    status, _, _ = await api.post(url, {"payout_token": "fake-payout-abcdef12", "last4": "4477"})
    assert status == 404
    status, page, _ = await api.get("/api/v1/wallet/card-form/" + "x" * 43)
    assert status == 200 and "устарела" in page
    assert (await wallet(api, tokens[WORKER]))["payout_methods"] == []
    for _ in range(3):
        status, _, _ = await api.post("/api/v1/wallet/payout-methods/card", token=tokens[WORKER])
        assert status == 201
    status, _, _ = await api.post("/api/v1/wallet/payout-methods/card", token=tokens[WORKER])
    assert status == 409  # незавершённых привязок не больше трёх


async def test_employer_links_card_and_pays_shift_with_it(world, provider):
    api, services, tokens = world
    status, body, _ = await api.post("/api/v1/wallet/cards", token=tokens[EMPLOYER])
    assert status == 201, body
    pending = body["data"]
    assert pending["status"] == "pending" and pending["confirmation_url"].startswith("https://pay.example.test/bind/")
    status, _, _ = await api.post("/api/v1/wallet/cards", token=tokens[WORKER])
    assert status == 403
    ref = (await services.db.fetchone("SELECT provider_ref FROM payment_methods WHERE id = ?",
                                      (pending["id"],)))["provider_ref"]
    provider.complete_binding(ref, last4="4444")
    cards = (await wallet(api, tokens[EMPLOYER]))["payment_methods"]
    assert [c["title"] for c in cards] == ["MasterCard •• 4444"]
    assert cards[0]["status"] == "active" and cards[0]["confirmation_url"] is None and cards[0]["is_default"]
    card_id = cards[0]["id"]

    other_shift = await make_shift(services, OTHER, start=START)
    status, _, _ = await api.post(f"/api/v1/shifts/{other_shift.id}/funding",
                                  {"source": "card", "method_id": card_id}, token=tokens[OTHER])
    assert status == 404  # чужую карту использовать нельзя
    shift = await make_shift(services, EMPLOYER, start=START, pay=3000, slots=2)
    status, _, _ = await api.post(f"/api/v1/shifts/{shift.id}/funding", {"source": "card"}, token=tokens[EMPLOYER])
    assert status == 422
    status, body, _ = await api.post(f"/api/v1/shifts/{shift.id}/funding",
                                     {"source": "card", "method_id": card_id}, token=tokens[EMPLOYER])
    assert status == 201, body
    assert body["data"]["status"] == "funded" and body["data"]["source"] == "card"
    assert provider.payment_requests[-1] == {"total": 6000, "payment_method_id": ref}
    assert "shift_funded" in api.notifier.names()
    data = await wallet(api, tokens[EMPLOYER])
    assert data["balance"]["reserved"] == 6000
    tx = data["transactions"][0]
    assert tx["kind"] == "shift_payment" and tx["amount"] == -6000 and tx["status"] == "held"
    assert tx["method_title"] == "MasterCard •• 4444" and tx["status_title"] == "В резерве"


async def test_cancelled_binding_disappears(world, provider):
    api, services, tokens = world
    _, body, _ = await api.post("/api/v1/wallet/cards", token=tokens[EMPLOYER])
    ref = (await services.db.fetchone("SELECT provider_ref FROM payment_methods WHERE id = ?",
                                      (body["data"]["id"],)))["provider_ref"]
    provider.complete_binding(ref, succeeded=False)
    assert (await wallet(api, tokens[EMPLOYER]))["payment_methods"] == []


async def test_topup_by_invoice_then_pay_from_balance_and_refund(world, provider):
    api, services, tokens = world
    status, _, _ = await api.post("/api/v1/wallet/topups", {"amount": 500}, token=tokens[EMPLOYER])
    assert status == 422
    status, body, _ = await api.post("/api/v1/wallet/topups", {"amount": 10_000}, token=tokens[EMPLOYER])
    assert status == 201, body
    topup = body["data"]
    assert topup["number"] == "НС-000001" and topup["status"] == "awaiting"
    assert topup["invoice"]["recipient"]["account"] and topup["invoice"]["payer"]["inn"] == COMPANY_INN
    assert "НС-000001" in topup["invoice"]["purpose"]
    assert (await wallet(api, tokens[EMPLOYER]))["balance"] == {"available": 0, "reserved": 0, "awaiting": 10_000}

    shift = await make_shift(services, EMPLOYER, start=START, pay=3000, slots=2)
    status, body, _ = await api.post(f"/api/v1/shifts/{shift.id}/funding", {"source": "balance"},
                                     token=tokens[EMPLOYER])
    assert status == 409 and "недостаточно" in body["error"]["message"]

    path = f"/api/v1/admin/topups/{topup['id']}/confirm"
    status, _, _ = await api.post(path, token=tokens[EMPLOYER])
    assert status == 403
    _, body, _ = await api.get("/api/v1/admin/topups", token=tokens[ADMIN])
    assert [t["number"] for t in body["data"]] == ["НС-000001"]
    status, body, _ = await api.post(path, {"bank_ref": "п/п 15 от 01.06"}, token=tokens[ADMIN])
    assert status == 200 and body["data"]["status"] == "paid"
    status, _, _ = await api.post(path, token=tokens[ADMIN])
    assert status == 409  # дважды не зачисляем
    assert (await wallet(api, tokens[EMPLOYER]))["balance"]["available"] == 10_000

    status, body, _ = await api.post(f"/api/v1/shifts/{shift.id}/funding", {"source": "balance"},
                                     token=tokens[EMPLOYER])
    assert status == 201, body
    assert body["data"]["status"] == "funded" and body["data"]["source"] == "balance"
    assert (await wallet(api, tokens[EMPLOYER]))["balance"] == {"available": 4000, "reserved": 6000, "awaiting": 0}

    status, _, _ = await api.post(f"/api/v1/shifts/{shift.id}/cancel", token=tokens[EMPLOYER])
    assert status == 200  # остаток возвращается сразу при отмене
    assert (await services.escrow.deposit_for(shift.id)).status == "settled"
    assert provider.refunds == []  # возврат — на баланс, не на карту
    data = await wallet(api, tokens[EMPLOYER])
    assert data["balance"] == {"available": 10_000, "reserved": 0, "awaiting": 0}
    kinds = [(t["kind"], t["amount"], t["status"]) for t in data["transactions"]]
    assert ("refund", 6000, "done") in kinds and ("shift_payment", -6000, "done") in kinds
    assert ("topup", 10_000, "done") in kinds
    refund = next(t for t in data["transactions"] if t["kind"] == "refund")
    assert refund["method_title"] == "На баланс"
    ledger = await services.db.fetchone("SELECT SUM(amount) AS n FROM balance_entries WHERE user_id = ?", (EMPLOYER,))
    assert ledger["n"] == 10_000

    status, body, _ = await api.delete("/api/v1/me", token=tokens[EMPLOYER])
    assert status == 409 and "баланс" in body["error"]["message"]


async def test_topup_cancel_and_ownership(world):
    api, _, tokens = world
    _, body, _ = await api.post("/api/v1/wallet/topups", {"amount": 5000}, token=tokens[EMPLOYER])
    topup_id = body["data"]["id"]
    status, _, _ = await api.delete(f"/api/v1/wallet/topups/{topup_id}", token=tokens[OTHER])
    assert status == 404
    status, body, _ = await api.delete(f"/api/v1/wallet/topups/{topup_id}", token=tokens[EMPLOYER])
    assert status == 200 and body["data"]["status"] == "cancelled"
    status, _, _ = await api.post(f"/api/v1/admin/topups/{topup_id}/confirm", token=tokens[ADMIN])
    assert status == 409
    status, _, _ = await api.post("/api/v1/wallet/topups", {"amount": 5000}, token=tokens[WORKER])
    assert status == 403


async def test_switching_from_checkout_to_balance_cancels_payment_page(world, provider):
    api, services, tokens = world
    await services.wallet.confirm_topup(ADMIN, (await services.wallet.create_topup(
        await services.users.require(EMPLOYER), 20_000)).id)
    shift = await make_shift(services, EMPLOYER, start=START, pay=3000, slots=2)
    status, body, _ = await api.post(f"/api/v1/shifts/{shift.id}/funding", token=tokens[EMPLOYER])
    assert status == 201 and body["data"]["status"] == "pending"
    payment_id = (await services.escrow.deposit_for(shift.id)).provider_payment_id
    status, body, _ = await api.post(f"/api/v1/shifts/{shift.id}/funding", {"source": "balance"},
                                     token=tokens[EMPLOYER])
    assert status == 201 and body["data"]["status"] == "funded"
    assert provider.payments[payment_id].status == "cancelled"
    assert (await wallet(api, tokens[EMPLOYER]))["balance"]["available"] == 14_000


async def test_methods_default_remove_and_isolation(world):
    api, services, tokens = world
    ids = []
    for bank in ("Сбербанк", "ВТБ"):
        _, body, _ = await api.post("/api/v1/wallet/payout-methods/sbp", {"phone": "+79781234567", "bank": bank},
                                    token=tokens[WORKER])
        ids.append(body["data"]["id"])
    assert ids[0] == ids[1]  # тот же номер — обновили банк, а не завели дубль
    _, body, _ = await api.post("/api/v1/wallet/payout-methods/sbp", {"phone": "+79785550000", "bank": "Сбербанк"},
                                token=tokens[WORKER])
    second = body["data"]["id"]
    methods = (await wallet(api, tokens[WORKER]))["payout_methods"]
    assert [(m["id"], m["is_default"]) for m in methods] == [(second, True), (ids[0], False)]
    status, body, _ = await api.post(f"/api/v1/wallet/methods/{ids[0]}/default", token=tokens[WORKER])
    assert status == 200 and body["data"]["is_default"]
    assert (await payout_destination(services.db, WORKER)).bank == "ВТБ"
    for uid in (OTHER, EMPLOYER):
        status, _, _ = await api.delete(f"/api/v1/wallet/methods/{ids[0]}", token=tokens[uid])
        assert status == 404
    status, _, _ = await api.delete(f"/api/v1/wallet/methods/{ids[0]}", token=tokens[WORKER])
    assert status == 204
    methods = (await wallet(api, tokens[WORKER]))["payout_methods"]
    assert [(m["id"], m["is_default"]) for m in methods] == [(second, True)]
    status, _, _ = await api.delete(f"/api/v1/wallet/methods/{second}", token=tokens[WORKER])
    assert status == 204
    assert await payout_destination(services.db, WORKER) is None


async def test_bot_bank_becomes_wallet_method(world):
    api, services, tokens = world
    await services.users.set_payout_bank(WORKER, "Сбербанк")
    methods = (await wallet(api, tokens[WORKER]))["payout_methods"]
    assert [m["title"] for m in methods] == ["СБП · Сбербанк · +7 978 ***-**-67"]
    await services.users.set_payout_bank(WORKER, "Альфа-Банк")
    methods = (await wallet(api, tokens[WORKER]))["payout_methods"]
    assert [m["bank"] for m in methods] == ["Альфа-Банк"]


async def test_sbp_banks_and_history_pagination(world, provider, clock):
    api, services, tokens = world
    _, body, _ = await api.get("/api/v1/wallet/sbp-banks", token=tokens[WORKER])
    assert "Сбербанк" in body["data"] and "Т-Банк" in body["data"]
    await services.users.set_payout_bank(WORKER, "Сбербанк")
    await work_and_confirm(services, provider, clock)
    status, body, _ = await api.get("/api/v1/wallet/transactions?limit=1", token=tokens[WORKER])
    assert status == 200 and len(body["data"]) == 1 and body["meta"]["has_more"] is False
    assert body["data"][0]["status"] == "pending" and body["data"][0]["status_title"] == "Ждёт выплаты"
    status, body, _ = await api.get("/api/v1/wallet/transactions?offset=1", token=tokens[WORKER])
    assert body["data"] == []


async def test_deleted_worker_methods_are_wiped(world):
    api, services, tokens = world
    await api.post("/api/v1/wallet/payout-methods/sbp", {"phone": "+79780001122", "bank": "ВТБ"}, token=tokens[WORKER])
    status, _, _ = await api.delete("/api/v1/me", token=tokens[WORKER])
    assert status == 204
    row = await services.db.fetchone("SELECT status, phone, token FROM payment_methods WHERE user_id = ?", (WORKER,))
    assert row["status"] == "removed" and row["phone"] is None and row["token"] is None


async def test_migration_moves_bot_bank_into_wallet():
    import aiosqlite

    from smena_bot.db import MIGRATIONS, SCHEMA, Database

    db = Database(":memory:")
    db._conn = await aiosqlite.connect(":memory:")
    db._conn.row_factory = aiosqlite.Row
    await db._conn.executescript(SCHEMA)
    for number, statement in enumerate(MIGRATIONS[:8], start=1):
        await db._conn.executescript(statement)
        await db._conn.execute(f"PRAGMA user_version = {number}")
    await db.execute(
        "INSERT INTO users (id, role, full_name, phone, region, city, inn, consent_at, created_at, payout_bank) "
        "VALUES (1, 'worker', 'Иван', '+79781234567', 'Крым', 'Симферополь', '500100732259', ?, ?, 'Сбербанк')", (NOW.isoformat(), NOW.isoformat()))
    try:
        await db._migrate()
        row = await db.fetchone("SELECT * FROM payment_methods WHERE user_id = 1")
        assert row["title"] == "СБП · Сбербанк · +7 978 ***-**-67"
        assert row["is_default"] == 1 and row["status"] == "active"
        assert (await payout_destination(db, 1)).method_id == row["id"]
    finally:
        await db.close()
