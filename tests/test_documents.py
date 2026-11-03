"""Документы: оферта, договор и акт по смене (ПЭП), счёт на пополнение, PDF и ссылки на него."""
from dataclasses import replace
from datetime import timedelta
from urllib.parse import urlparse

import pytest

from smena_bot.services.legal import OFFER_VERSION
from smena_bot.services.pdf import find_fonts, rubles_in_words
from tests import escrow_helpers
from tests.conftest import NOW
from tests.escrow_helpers import ADMIN, funded_shift
from tests.factories import SIMF, make_employer, make_worker

provider, services, settings = escrow_helpers.provider, escrow_helpers.services, escrow_helpers.settings

EMPLOYER, WORKER, OTHER = 200, 100, 201
START = NOW + timedelta(days=1)
UA = {"User-Agent": "NaSmenu/1.0 (iPhone; iOS 18.0)"}


@pytest.fixture
async def world(api):
    services = api.context.services
    await make_employer(services, user_id=EMPLOYER)
    await make_employer(services, user_id=OTHER, inn="7728168971")
    await make_worker(services, user_id=WORKER)
    await services.users.set_payout_bank(WORKER, "Сбербанк")
    tokens = {uid: await api.login(uid) for uid in (EMPLOYER, OTHER, WORKER, ADMIN)}
    return api, services, tokens


async def docs(api, token, query=""):
    status, body, _ = await api.get(f"/api/v1/documents{query}", token=token)
    assert status == 200, body
    return body["data"], body["meta"]


async def booked(api, services, provider, tokens, **kw):
    shift = await funded_shift(services, provider, start=START, pay=kw.pop("pay", 3000), slots=2, **kw)
    status, body, _ = await api.post(f"/api/v1/shifts/{shift.id}/bookings", token=tokens[WORKER], headers=UA)
    assert status == 201, body
    return shift, body["data"]["id"]


async def worked(api, services, provider, clock, tokens, **kw):
    shift, booking_id = await booked(api, services, provider, tokens, **kw)
    clock.set(START)
    await services.attendance.check_in_by_location(WORKER, booking_id, *SIMF)
    clock.set(START + timedelta(hours=8))
    await services.attendance.check_out(WORKER, booking_id)
    return shift, booking_id


def test_rubles_in_words():
    assert rubles_in_words(3000) == "Три тысячи рублей 00 копеек"
    assert rubles_in_words(21) == "Двадцать один рубль 00 копеек"


async def test_offer_accept_and_enforcement(world, api):
    _, services, tokens = world
    api.context.services.settings = replace(services.settings, offer_required=1)
    docs_service = services.documents
    docs_service.settings = api.context.services.settings
    _, body, _ = await api.get("/api/v1/meta")
    assert body["data"]["documents"]["offer_version"] == OFFER_VERSION
    assert body["data"]["documents"]["offer_url"].endswith("/api/v1/legal/offer")
    _, body, _ = await api.get("/api/v1/me", token=tokens[WORKER])
    offer = body["data"]["offer"]
    assert offer["accepted"] is False and offer["version"] == OFFER_VERSION and offer["required"] is True
    status, body, _ = await api.post("/api/v1/wallet/topups", {"amount": 10_000}, token=tokens[EMPLOYER])
    assert status == 409 and body["error"]["code"] == "offer_required"
    status, body, _ = await api.post("/api/v1/legal/offer/accept", {"version": "2020-01-01"}, token=tokens[WORKER])
    assert status == 409
    status, body, _ = await api.post("/api/v1/legal/offer/accept", {"version": OFFER_VERSION},
                                     token=tokens[WORKER], headers=UA)
    assert status == 200, body
    assert body["data"]["offer"]["accepted"] is True and body["data"]["offer"]["accepted_at"]
    doc = body["data"]["document"]
    assert doc["kind"] == "offer" and doc["status"] == "signed" and doc["signatures"][0]["party"] == "worker"
    # повторное принятие не плодит документы
    status, _, _ = await api.post("/api/v1/legal/offer/accept", {"version": OFFER_VERSION}, token=tokens[WORKER])
    assert status == 200
    items, _ = await docs(api, tokens[WORKER], "?kind=offer")
    assert len(items) == 1
    row = await services.db.fetchone("SELECT * FROM signatures WHERE document_id = ?", (doc["id"],))
    assert row["channel"] == "app" and row["user_agent"].startswith("NaSmenu") and row["session_id"]
    assert row["ip"] and row["content_hash"] == doc["content_hash"]
    status, text, headers = await api.get("/api/v1/legal/offer")
    assert status == 200 and "Простая электронная подпись" in text and headers["Content-Type"].startswith("text/html")


async def test_shift_publish_requires_offer(world, api):
    _, services, tokens = world
    services.documents.settings = replace(services.settings, offer_required=1)
    status, body, _ = await api.post("/api/v1/shifts", {"title": "x"}, token=tokens[EMPLOYER])
    assert status == 409 and body["error"]["code"] == "offer_required"
    await services.documents.accept_offer(EMPLOYER, OFFER_VERSION)
    status, body, _ = await api.post("/api/v1/shifts", {"title": "x"}, token=tokens[EMPLOYER])
    assert status == 422  # дальше — обычная проверка формы


async def test_contract_on_booking_and_cancellation(world, provider):
    api, services, tokens = world
    shift, booking_id = await booked(api, services, provider, tokens)
    items, _ = await docs(api, tokens[WORKER], f"?booking_id={booking_id}")
    [contract] = items
    assert contract["kind"] == "contract" and contract["number"] == f"Д-{booking_id:06d}"
    assert contract["status"] == "signed" and contract["amount"] == 3000
    assert contract["counterparty"] == "ООО Ромашка"
    assert {s["party"] for s in contract["signatures"]} == {"employer", "worker"}
    assert contract["can_sign"] is False
    employer_view, _ = await docs(api, tokens[EMPLOYER], "?kind=contract")
    assert employer_view[0]["counterparty"] == "Иван Петров"
    row = await services.db.fetchone("SELECT * FROM signatures WHERE document_id = ? AND party = 'worker'",
                                     (contract["id"],))
    assert row["channel"] == "app" and row["method"] == "booking"
    # чужой документ не виден
    status, _, _ = await api.get(f"/api/v1/documents/{contract['id']}", token=tokens[OTHER])
    assert status == 404
    status, _, _ = await api.get(f"/api/v1/documents/{contract['id']}", token=tokens[ADMIN])
    assert status in (200, 403)  # админ без профиля — guard решает сам
    status, _, _ = await api.post(f"/api/v1/bookings/{booking_id}/cancel", token=tokens[WORKER])
    assert status == 200
    _, body, _ = await api.get(f"/api/v1/documents/{contract['id']}", token=tokens[WORKER])
    assert body["data"]["status"] == "cancelled"


async def test_shift_cancel_cancels_contracts(world, provider):
    api, services, tokens = world
    shift, booking_id = await booked(api, services, provider, tokens)
    status, _, _ = await api.post(f"/api/v1/shifts/{shift.id}/cancel", token=tokens[EMPLOYER])
    assert status == 200
    [contract], _ = await docs(api, tokens[WORKER], "?kind=contract")
    assert contract["status"] == "cancelled"


async def test_act_on_confirm_then_worker_signs(world, provider, clock):
    api, services, tokens = world
    _, booking_id = await worked(api, services, provider, clock, tokens)
    status, _, _ = await api.post(f"/api/v1/bookings/{booking_id}/confirm", token=tokens[EMPLOYER])
    assert status == 200
    [act], meta = await docs(api, tokens[WORKER], "?kind=act")
    assert act["number"] == f"А-{booking_id:06d}" and act["status"] == "awaiting" and act["amount"] == 3000
    assert act["can_sign"] is True and meta["awaiting"] == 1
    assert [s["party"] for s in act["signatures"]] == ["employer"]
    _, body, _ = await api.get("/api/v1/me", token=tokens[WORKER])
    assert body["data"]["documents_awaiting"] == 1
    status, _, _ = await api.post(f"/api/v1/documents/{act['id']}/sign", token=tokens[OTHER])
    assert status == 404
    status, body, _ = await api.post(f"/api/v1/documents/{act['id']}/sign", token=tokens[WORKER], headers=UA)
    assert status == 200, body
    assert body["data"]["status"] == "signed" and body["data"]["can_sign"] is False
    status, _, _ = await api.post(f"/api/v1/documents/{act['id']}/sign", token=tokens[WORKER])
    assert status == 409
    _, meta = await docs(api, tokens[WORKER])
    assert meta["awaiting"] == 0
    # договор нельзя «подписать» повторно
    [contract], _ = await docs(api, tokens[WORKER], "?kind=contract")
    status, _, _ = await api.post(f"/api/v1/documents/{contract['id']}/sign", token=tokens[WORKER])
    assert status == 409


async def test_act_on_auto_confirm(world, provider, clock):
    api, services, tokens = world
    shift, booking_id = await worked(api, services, provider, clock, tokens)
    clock.set(shift.ends_at + timedelta(hours=24))
    assert await services.attendance.auto_confirm()
    [act], _ = await docs(api, tokens[EMPLOYER], "?kind=act")
    assert act["status"] == "awaiting" and act["signatures"] == []
    doc = await services.documents.get(act["id"])
    assert doc.content["accepted_by"] == "auto"


async def test_act_after_dispute(world, provider, clock):
    api, services, tokens = world
    _, booking_id = await worked(api, services, provider, clock, tokens)
    view = await services.escrow.open_dispute(EMPLOYER, booking_id, "not_worked", "Ушёл через два часа после начала")
    await services.escrow.resolve_dispute(ADMIN, view.dispute.id, 1000, "Отработал 3 часа из 8")
    [act], _ = await docs(api, tokens[WORKER], "?kind=act")
    assert act["amount"] == 1000
    assert (await services.documents.get(act["id"])).content["accepted_by"] == "dispute"


async def test_invoice_follows_topup(world):
    api, services, tokens = world
    status, body, _ = await api.post("/api/v1/wallet/topups", {"amount": 10_000}, token=tokens[EMPLOYER])
    assert status == 201, body
    topup = body["data"]
    assert topup["document_id"]
    _, body, _ = await api.get(f"/api/v1/documents/{topup['document_id']}", token=tokens[EMPLOYER])
    invoice = body["data"]
    assert invoice["kind"] == "invoice" and invoice["number"] == topup["number"] and invoice["status"] == "issued"
    status, _, _ = await api.post(f"/api/v1/admin/topups/{topup['id']}/confirm", token=tokens[ADMIN])
    assert status == 200
    _, body, _ = await api.get(f"/api/v1/documents/{topup['document_id']}", token=tokens[EMPLOYER])
    assert body["data"]["status"] == "paid"
    items, _ = await docs(api, tokens[EMPLOYER], f"?topup_id={topup['id']}")
    assert [d["id"] for d in items] == [topup["document_id"]]


async def test_list_pagination_and_filters(world, provider, clock):
    api, services, tokens = world
    await worked(api, services, provider, clock, tokens)
    items, meta = await docs(api, tokens[WORKER], "?limit=1")
    assert len(items) == 1 and meta["has_more"] is False
    items, _ = await docs(api, tokens[WORKER], "?kind=weird")
    assert len(items) == 1  # неизвестный вид — без фильтра
    items, _ = await docs(api, tokens[OTHER])
    assert items == []


async def test_pdf_link_and_download(world, provider, clock):
    if find_fonts() is None:
        pytest.skip("нет шрифтов с кириллицей")
    api, services, tokens = world
    _, booking_id = await worked(api, services, provider, clock, tokens)
    await services.attendance.confirm(EMPLOYER, booking_id)
    status, body, _ = await api.post("/api/v1/wallet/topups", {"amount": 10_000}, token=tokens[EMPLOYER])
    await services.documents.accept_offer(WORKER, OFFER_VERSION)
    worker_docs, _ = await docs(api, tokens[WORKER])
    employer_docs, _ = await docs(api, tokens[EMPLOYER])
    assert {d["kind"] for d in worker_docs} == {"offer", "contract", "act"}
    for doc, token in [(d, tokens[WORKER]) for d in worker_docs] + [(employer_docs[0], tokens[EMPLOYER])]:
        status, body, _ = await api.post(f"/api/v1/documents/{doc['id']}/link", token=token)
        assert status == 200
        link = body["data"]
        assert link["filename"].endswith(".pdf")
        url = urlparse(link["url"])
        assert url.path == f"/api/v1/documents/{doc['id']}/pdf"
        resp = await api.client.get(f"{url.path}?{url.query}")
        data = await resp.read()
        assert resp.status == 200 and data.startswith(b"%PDF"), doc["kind"]
        assert resp.headers["Content-Type"] == "application/pdf"
    # с токеном — тоже можно, чужим — нельзя
    act = next(d for d in worker_docs if d["kind"] == "act")
    resp = await api.client.get(f"/api/v1/documents/{act['id']}/pdf",
                                headers={"Authorization": f"Bearer {tokens[WORKER]}"})
    assert resp.status == 200 and (await resp.read()).startswith(b"%PDF")
    resp = await api.client.get(f"/api/v1/documents/{act['id']}/pdf",
                                headers={"Authorization": f"Bearer {tokens[OTHER]}"})
    assert resp.status == 404
    # подделка и истечение ссылки
    _, body, _ = await api.post(f"/api/v1/documents/{act['id']}/link", token=tokens[WORKER])
    url = urlparse(body["data"]["url"])
    other = next(d for d in worker_docs if d["kind"] == "contract")
    resp = await api.client.get(f"/api/v1/documents/{other['id']}/pdf?{url.query}")
    assert resp.status == 404
    resp = await api.client.get(f"/api/v1/documents/{act['id']}/pdf")
    assert resp.status == 404
    clock.set(clock.now() + timedelta(minutes=11))
    resp = await api.client.get(f"{url.path}?{url.query}")
    assert resp.status == 404
