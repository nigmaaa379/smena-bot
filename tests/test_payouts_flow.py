"""Сценарии «Заработок» и админских выплат через Dispatcher."""
from smena_bot.bot import keyboards as kb
from smena_bot.bot.handlers.payouts import PaidCb
from tests.factories import make_employer, make_worker
from tests.test_payouts import complete_shift

WORKER, EMPLOYER, ADMIN = 1, 200, 999


async def setup(h, clock):
    await make_employer(h.services)
    await make_worker(h.services, user_id=WORKER)
    return await complete_shift(h.services, clock, worker_id=WORKER, title="Грузчик")


async def test_earnings_screen_and_bank(harness, clock):
    h = harness
    await setup(h, clock)
    await h.send(WORKER, kb.BTN_EARNINGS)
    text = h.last_text(WORKER)
    assert "Ожидает выплаты: <b>2 500 ₽</b>" in text and "Грузчик" in text and "банк: не указан" in text
    await h.click(WORKER, "Указать банк")
    await h.send(WORKER, "2200 1234 5678 9012")
    assert "номер карты" in h.last_text(WORKER)
    await h.send(WORKER, "РНКБ")
    assert "Банк для выплат: РНКБ" in h.last_text(WORKER)
    await h.send(WORKER, kb.BTN_EARNINGS)
    assert "банк: РНКБ" in h.last_text(WORKER)


async def test_earnings_requires_worker(harness, clock):
    h = harness
    await setup(h, clock)
    await h.send(EMPLOYER, kb.BTN_EARNINGS)
    assert "доступна исполнителям" in h.last_text(EMPLOYER)


async def test_admin_marks_payout_and_worker_notified(harness, clock):
    h = harness
    await setup(h, clock)
    await h.send(ADMIN, "/payouts")
    assert "К выплате: 1 на сумму 2 500 ₽" in h.last_text(ADMIN)
    await h.click(ADMIN, "Выплачено #")
    assert "Выплата 2 500 ₽" in h.last_text(WORKER) and "СБП" in h.last_text(WORKER)
    await h.send(ADMIN, "/payouts")
    assert "Невыплаченных начислений нет" in h.last_text(ADMIN)
    await h.send(WORKER, kb.BTN_EARNINGS)
    assert "Выплачено всего: 2 500 ₽" in h.last_text(WORKER)


async def test_non_admin_cannot_see_or_mark(harness, clock):
    h = harness
    await setup(h, clock)
    await h.send(WORKER, "/payouts")
    await h.send(WORKER, "/payouts_csv")
    assert not any("К выплате" in t for t in h.texts_to(WORKER))
    assert not any(type(r).__name__ == "SendDocument" for r in h.session.requests)
    pid = (await h.services.payouts.list_pending())[0].payout.id
    await h.press(WORKER, PaidCb(id=pid).pack())
    assert "Недостаточно прав." in h.alerts()
    assert (await h.services.payouts.pending_summary())[0] == 1


async def test_admin_csv_export(harness, clock):
    h = harness
    await h.send(ADMIN, "/payouts_csv")
    assert "Невыплаченных начислений нет" in h.last_text(ADMIN)
    await setup(h, clock)
    await h.send(ADMIN, "/payouts_csv")
    docs = [r for r in h.session.requests if type(r).__name__ == "SendDocument"]
    assert len(docs) == 1 and docs[0].chat_id == ADMIN
    assert docs[0].document.filename.endswith(".csv")
