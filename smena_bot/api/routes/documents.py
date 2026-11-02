"""Документы: оферта, договоры и акты по сменам, счета на пополнение; подписание ПЭП и PDF."""
from __future__ import annotations

from urllib.parse import quote

from aiohttp import web

from ...services.documents import KINDS, Document
from ...services.errors import NotFoundError
from ...services.legal import offer_html
from ..context import PRINCIPAL, ctx
from ..guards import current_user
from ..parsing import Fields, path_id, read_json
from ..responses import ok
from ..serializers import iso

routes = web.RouteTableDef()


def document_json(c, doc: Document, user_id: int) -> dict:
    docs = c.services.documents
    return {
        "id": doc.id,
        "kind": doc.kind,
        "kind_title": {"offer": "Оферта", "contract": "Договор", "act": "Акт", "invoice": "Счёт"}[doc.kind],
        "number": doc.number,
        "title": doc.title,
        "status": doc.status,
        "status_title": doc.status_title,
        "amount": doc.amount,
        "created_at": iso(doc.created_at, c.tz),
        "shift_id": doc.shift_id,
        "booking_id": doc.booking_id,
        "topup_id": doc.topup_id,
        "counterparty": _counterparty(doc, docs.party_of(user_id, doc)),
        "can_sign": docs.can_sign(user_id, doc),
        "content_hash": doc.content_hash,
        "signatures": [{"party": s.party, "signer": s.signer, "signed_at": iso(s.signed_at, c.tz), "how": s.how}
                       for s in doc.signatures],
    }


def _counterparty(doc: Document, party: str | None) -> str | None:
    content = doc.content
    if doc.kind in ("contract", "act"):
        return content["employer"]["short_name"] if party == "worker" else content["worker"]["name"]
    if doc.kind == "invoice":
        return (content.get("recipient") or {}).get("name")
    return None


def _int(value: str | None) -> int | None:
    return int(value) if value and value.isdigit() and len(value) < 12 else None


@routes.get("/api/v1/documents")
async def list_documents(request: web.Request) -> web.Response:
    c = ctx(request)
    user = await current_user(request)
    kind = request.query.get("kind")
    offset = max(0, min(_int(request.query.get("offset")) or 0, 10_000))
    limit = max(1, min(_int(request.query.get("limit")) or 50, 100))
    docs = await c.services.documents.list_for(
        user.id, kind=kind if kind in KINDS else None, booking_id=_int(request.query.get("booking_id")),
        topup_id=_int(request.query.get("topup_id")), offset=offset, limit=limit + 1)
    return ok([document_json(c, d, user.id) for d in docs[:limit]],
              meta={"offset": offset, "limit": limit, "has_more": len(docs) > limit,
                    "awaiting": await c.services.documents.awaiting_count(user.id)})


@routes.get("/api/v1/documents/{id}")
async def get_document(request: web.Request) -> web.Response:
    c = ctx(request)
    user = await current_user(request)
    return ok(document_json(c, await c.services.documents.get_for(user.id, path_id(request)), user.id))


@routes.post("/api/v1/documents/{id}/sign")
async def sign_document(request: web.Request) -> web.Response:
    """Подписание ПЭП: ключ — сессия приложения, в журнал пишутся время, сессия, IP и устройство."""
    c = ctx(request)
    user = await current_user(request)
    doc = await c.services.documents.sign(user.id, path_id(request))
    return ok(document_json(c, doc, user.id))


@routes.post("/api/v1/documents/{id}/link")
async def document_link(request: web.Request) -> web.Response:
    """Короткоживущая ссылка на PDF — приложение открывает её в браузере без токена сессии."""
    c = ctx(request)
    user = await current_user(request)
    doc = await c.services.documents.get_for(user.id, path_id(request))
    url, expires = c.services.documents.link(doc.id)
    return ok({"url": url, "expires_at": iso(expires, c.tz), "filename": c.services.documents.filename(doc)})


@routes.get("/api/v1/documents/{id}/pdf")
async def document_pdf(request: web.Request) -> web.Response:
    c = ctx(request)
    docs = c.services.documents
    doc_id = path_id(request)
    if request.get(PRINCIPAL) is not None:
        doc = await docs.get_for((await current_user(request)).id, doc_id)
    elif docs.verify(doc_id, request.query.get("exp", ""), request.query.get("sig", "")):
        doc = await docs.get(doc_id)
        if doc is None:
            raise NotFoundError("Документ не найден.")
    else:
        raise NotFoundError("Ссылка на документ устарела — откройте его в приложении ещё раз.")
    body = await docs.pdf(doc)
    name = docs.filename(doc)
    return web.Response(body=body, content_type="application/pdf", headers={
        "Content-Disposition": f"inline; filename=\"document-{doc.id}.pdf\"; filename*=UTF-8''{quote(name)}",
        "Content-Security-Policy": "default-src 'none'; object-src 'self'; frame-ancestors 'none'",
    })


@routes.get("/api/v1/legal/offer")
async def offer_page(request: web.Request) -> web.Response:
    c = ctx(request)
    return web.Response(text=offer_html(c.services.settings), content_type="text/html", headers={
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"})


@routes.get("/api/v1/legal/offer/status")
async def offer_status(request: web.Request) -> web.Response:
    c = ctx(request)
    user = await current_user(request)
    return ok(await c.services.documents.offer_status(user.id))


@routes.post("/api/v1/legal/offer/accept")
async def accept_offer(request: web.Request) -> web.Response:
    c = ctx(request)
    user = await current_user(request)
    fields = Fields(await read_json(request))
    version = fields.string("version", max_len=20)
    fields.check()
    doc = await c.services.documents.accept_offer(user.id, version)
    return ok({"offer": await c.services.documents.offer_status(user.id), "document": document_json(c, doc, user.id)})
