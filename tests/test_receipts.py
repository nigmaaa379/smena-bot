"""Чеки 54-ФЗ: комиссия сервиса по смене, возврат неиспользованной комиссии, автоплатёж за тариф."""
import json
from datetime import timedelta

import pytest

from smena_bot.config import Settings
from smena_bot.services.container import Services
from smena_bot.services.payments import FakeProvider, YooKassaProvider
from smena_bot.services.receipts import MAX_ATTEMPTS
from smena_bot.services.wallet import credit_balance
from tests.conftest import NOW
from tests.factories import SIMF, make_employer, make_shift, make_worker

EMPLOYER, WORKER = 200, 100
START = NOW + timedelta(days=1)


def _settings(**kw):
    base = dict(bot_token="42:TEST", npd_check="fake", admin_ids=frozenset({999}), payment_provider="fake",
                access_ttl_min=30 * 24 * 60, offer_required=0, early_access_min=0, payout_delay_h=0, receipts=1)
    base.update(kw)
    return Settings(**base)


@pytest.fixture
def provider():
    return FakeProvider(auto_succeed=False)


@pytest.fixture
def services(db, clock, provider):
    return Services.build(db, clock, _settings(), provider=provider)


async def _fund(services, provider, **kw):
    shift = await make_shift(services, start=START, **kw)
    funding, _ = await services.escrow.start_funding(EMPLOYER, shift.id)
    provider.complete(funding.deposit.provider_payment_id)
    funding, _ = await services.escrow.refresh_funding(EMPLOYER, shift.id)
    return funding


async def test_fee_receipt_on_payment_and_refund_receipt_on_settle(services, provider, clock):
    await make_employer(services, user_id=EMPLOYER)
    await make_worker(services, user_id=WORKER)
    await services.users.set_payout_bank(WORKER, "Сбербанк")
    funding = await _fund(services, provider, pay=3000, slots=2)
    fee = funding.deposit.fee
    assert fee > 0
    # повторная синхронизация (вебхук + опрос) не дублирует чек
    await services.escrow.handle_webhook(funding.deposit.provider_payment_id)
    [receipt] = provider.receipts
    assert receipt["kind"] == "payment" and receipt["amount"] == fee
    assert receipt["payment_id"] == funding.deposit.provider_payment_id
    assert receipt["customer"]["email"] == "docs@romashka.ru" and receipt["customer"]["inn"]
    assert "смена №" in receipt["description"]
    # вышел один из двух — часть комиссии возвращается, на неё чек возврата
    booking = await services.bookings.book(WORKER, funding.shift.id)
    clock.set(START)
    await services.attendance.check_in_by_location(WORKER, booking.id, *SIMF)
    clock.set(START + timedelta(hours=8))
    await services.attendance.check_out(WORKER, booking.id)
    await services.attendance.confirm(EMPLOYER, booking.id)
    await services.escrow.execute_payouts()
    clock.set(START + timedelta(hours=8 + 72))
    await services.shifts.close_finished()
    [deposit] = await services.escrow.settle_finished()
    assert 0 < deposit.fee_charged < fee
    refund = provider.receipts[-1]
    assert refund["kind"] == "refund" and refund["amount"] == fee - deposit.fee_charged
    rows = await services.receipts.recent()
    assert [(r["kind"], r["status"]) for r in rows] == [("refund", "sent"), ("payment", "sent")]


async def test_no_receipts_when_disabled_or_paid_from_balance(db, clock, provider):
    off = Services.build(db, clock, _settings(receipts=0), provider=provider)
    await make_employer(off, user_id=EMPLOYER)
    await _fund(off, provider)
    assert provider.receipts == []
    on = Services.build(db, clock, _settings(), provider=provider)
    await credit_balance(db, NOW.isoformat(), EMPLOYER, 100_000, kind="topup")
    shift = await make_shift(on, start=START, title="С баланса")
    funding, _ = await on.escrow.start_funding(EMPLOYER, shift.id, source="balance")
    assert funding.shift.funded
    assert provider.receipts == []     # пополнение по счёту — безналичный расчёт между организациями


async def test_failed_receipt_is_retried_then_alerted(services, provider, clock, caplog):
    await make_employer(services, user_id=EMPLOYER)
    provider.fail_receipts = True
    funding = await _fund(services, provider)
    [row] = await services.receipts.recent()
    assert row["status"] == "pending" and row["attempts"] == 1 and funding.shift.funded
    provider.fail_receipts = False
    assert await services.receipts.process_pending() == 1
    assert (await services.receipts.recent())[0]["status"] == "sent"
    assert await services.receipts.process_pending() == 0
    # касса не принимает чек долго — после MAX_ATTEMPTS ошибка уходит администраторам
    provider.fail_receipts = True
    other = await _fund(services, provider, title="Вторая")
    for _ in range(MAX_ATTEMPTS):
        await services.receipts.process_pending()
    row = (await services.receipts.recent())[0]
    assert row["ref_id"] == other.deposit.id and row["status"] == "failed" and row["attempts"] == MAX_ATTEMPTS
    assert any(r.levelname == "ERROR" and "пробейте вручную" in r.getMessage() for r in caplog.records)


async def test_autopay_receipt(db, clock):
    provider = FakeProvider(auto_succeed=True)
    services = Services.build(db, clock, _settings(), provider=provider)
    await make_employer(services, user_id=EMPLOYER)
    await services.wallet.start_card_binding(await services.users.require(EMPLOYER))
    await credit_balance(db, NOW.isoformat(), EMPLOYER, 5978, kind="topup")
    await services.billing.change(EMPLOYER, "business")
    assert provider.receipts == []     # тариф с баланса — без чека
    await services.billing.set_autopay(EMPLOYER, True)
    clock.set(NOW + timedelta(days=30, minutes=1))
    [event] = await services.billing.renew_due()
    assert event.via == "card"
    [receipt] = provider.receipts
    assert receipt["kind"] == "payment" and receipt["amount"] == 5978 and "тариф «Бизнес»" in receipt["description"]


async def test_yookassa_receipt_body():
    calls = []

    class Recorder(YooKassaProvider):
        async def _call(self, method, path, body=None, idempotence_key=None):
            calls.append((method, path, body, idempotence_key))
            return {"id": "rcpt-1"}

    provider = Recorder("shop", "key", "https://x", receipt_vat_code=11, receipt_tax_system_code=1)
    receipt_id = await provider.create_receipt(payment_id="pay-1", kind="refund", amount=329, description="Услуги",
                                               customer={"email": "a@b.ru"}, idempotence_key="receipt-deposit-1-refund")
    assert receipt_id == "rcpt-1"
    method, path, body, key = calls[0]
    assert (method, path, key) == ("POST", "/receipts", "receipt-deposit-1-refund")
    assert body["type"] == "refund" and body["payment_id"] == "pay-1" and body["send"] is True
    assert body["tax_system_code"] == 1 and body["customer"] == {"email": "a@b.ru"}
    [item] = body["items"]
    assert item["amount"] == {"value": "329.00", "currency": "RUB"} and item["vat_code"] == 11
    assert item["payment_subject"] == "service" and item["payment_mode"] == "full_payment"
    assert body["settlements"] == [{"type": "cashless", "amount": {"value": "329.00", "currency": "RUB"}}]


def test_doctor_reports_config(tmp_path, monkeypatch, capsys):
    from smena_bot.ops import doctor

    key = tmp_path / "fcm.json"
    key.write_text(json.dumps({"type": "service_account", "private_key": "x", "project_id": "nasmenu-bf8e6"}))
    settings = _settings(payment_provider="yookassa", yookassa_shop_id="1", yookassa_secret_key="test_x",
                         fcm_service_account_path=str(key), apns_key_path=str(tmp_path / "none.p8"),
                         apns_key_id="K", apns_team_id="T", apns_topic="ru.nasmenu.app", vk_client_id="54879407")
    rows = {name: (status, note) for status, name, note in doctor.checks(settings)}
    assert rows["Пуши Android (FCM)"] == (doctor.OK, "nasmenu-bf8e6")
    assert rows["Пуши iOS (APNs)"][0] == doctor.WARN and "не найден" in rows["Пуши iOS (APNs)"][1]
    assert "ТЕСТОВЫЙ" in rows["ЮKassa (PAYMENT_PROVIDER=yookassa)"][1]
    assert rows["VK ID"][0] == doctor.OK and rows["Яндекс ID"][0] == doctor.OFF
    assert rows["Чеки 54-ФЗ (RECEIPTS=1)"][0] == doctor.OK
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    assert doctor.main() == 1 and "BOT_TOKEN" in capsys.readouterr().out
    monkeypatch.setenv("BOT_TOKEN", "42:TEST")
    assert doctor.main() == 0
