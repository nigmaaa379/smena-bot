"""Кошелёк: способы оплаты и выплат, баланс компании, пополнение по счёту, история операций."""
from __future__ import annotations

import html
import json
import secrets

from aiohttp import web

from ...services.errors import NotFoundError
from ..context import ctx
from ..guards import current_employer, current_user, current_worker, require_admin
from ..parsing import Fields, path_id, read_json
from ..responses import created, no_content, ok
from ..serializers import iso, method_json, topup_json, transaction_json

routes = web.RouteTableDef()


async def _topup_json(c, topup) -> dict:
    payer = await c.services.companies.get(topup.user_id)
    data = topup_json(topup, c.tz, recipient=c.services.settings.invoice_recipient,
                      purpose=c.services.wallet.purpose(topup), payer=payer)
    data["document_id"] = await c.services.documents.invoice_id(topup.id)  # счёт в PDF
    return data


async def wallet_payload(c, user) -> dict:
    wallet = c.services.wallet
    if user.is_worker:
        w = await wallet.worker_wallet(user)
        return {
            "role": "worker",
            "summary": {"guaranteed": w.guaranteed, "pending": w.pending, "paid": w.paid, "month": w.month,
                        "completed": w.completed, "failed": w.failed},
            "payout_methods": [method_json(m, c.tz) for m in w.methods],
            "can_add_card": wallet.cards_enabled,
            "transactions": [transaction_json(t, c.tz) for t in w.transactions],
        }
    w = await wallet.employer_wallet(user)
    return {
        "role": "employer",
        "balance": {"available": w.available, "reserved": w.reserved, "awaiting": w.awaiting},
        "payment_methods": [method_json(m, c.tz) for m in w.methods],
        "can_add_card": wallet.cards_enabled,
        "can_topup": wallet.topups_enabled,
        "topup_min": c.services.settings.topup_min,
        "topups": [await _topup_json(c, t) for t in w.topups],
        "transactions": [transaction_json(t, c.tz) for t in w.transactions],
    }


@routes.get("/api/v1/wallet")
async def get_wallet(request: web.Request) -> web.Response:
    c = ctx(request)
    return ok(await wallet_payload(c, await current_user(request)))


@routes.get("/api/v1/wallet/transactions")
async def list_transactions(request: web.Request) -> web.Response:
    c = ctx(request)
    user = await current_user(request)
    try:
        offset = max(0, min(int(request.query.get("offset", "0")), 10_000))
        limit = max(1, min(int(request.query.get("limit", "50")), 100))
    except ValueError:
        offset, limit = 0, 50
    items = await c.services.wallet.transactions(user, limit=limit + 1, offset=offset)
    return ok([transaction_json(t, c.tz) for t in items[:limit]],
              meta={"offset": offset, "limit": limit, "has_more": len(items) > limit})


@routes.get("/api/v1/wallet/sbp-banks")
async def sbp_banks(request: web.Request) -> web.Response:
    c = ctx(request)
    await current_user(request)
    return ok(await c.services.wallet.sbp_banks())


@routes.post("/api/v1/wallet/payout-methods/sbp")
async def add_sbp(request: web.Request) -> web.Response:
    c = ctx(request)
    user = await current_worker(request)
    fields = Fields(await read_json(request))
    phone = fields.string("phone", max_len=20)
    bank = fields.string("bank", max_len=60)
    fields.check()
    method = await c.services.wallet.add_sbp(user, phone, bank)
    return created(method_json(method, c.tz))


@routes.post("/api/v1/wallet/payout-methods/card")
async def start_payout_card(request: web.Request) -> web.Response:
    """Ссылка на страницу с виджетом платёжного партнёра: карту вводят там, нам приходит только токен."""
    c = ctx(request)
    user = await current_worker(request)
    method, nonce, expires = await c.services.wallet.start_payout_card(user)
    url = f"{c.services.settings.public_url.rstrip('/')}/api/v1/wallet/card-form/{nonce}"
    return created({"method": method_json(method, c.tz), "url": url, "expires_at": iso(expires, c.tz)})


@routes.post("/api/v1/wallet/cards")
async def start_card_binding(request: web.Request) -> web.Response:
    """Привязка карты работодателя: confirmation_url — страница платёжного партнёра."""
    c = ctx(request)
    user = await current_employer(request)
    method = await c.services.wallet.start_card_binding(user)
    return created(method_json(method, c.tz))


@routes.post("/api/v1/wallet/methods/{id}/default")
async def make_default(request: web.Request) -> web.Response:
    c = ctx(request)
    user = await current_user(request)
    method = await c.services.wallet.set_default(user.id, path_id(request))
    return ok(method_json(method, c.tz))


@routes.delete("/api/v1/wallet/methods/{id}")
async def remove_method(request: web.Request) -> web.Response:
    c = ctx(request)
    user = await current_user(request)
    await c.services.wallet.remove(user.id, path_id(request))
    return no_content()


@routes.post("/api/v1/wallet/topups")
async def create_topup(request: web.Request) -> web.Response:
    c = ctx(request)
    user = await current_employer(request)
    fields = Fields(await read_json(request))
    amount = fields.integer("amount", min_value=1, max_value=100_000_000)
    fields.check()
    await c.services.documents.require_offer(user.id)
    topup = await c.services.wallet.create_topup(user, amount)
    return created(await _topup_json(c, topup))


@routes.delete("/api/v1/wallet/topups/{id}")
async def cancel_topup(request: web.Request) -> web.Response:
    c = ctx(request)
    user = await current_employer(request)
    topup = await c.services.wallet.cancel_topup(user.id, path_id(request))
    return ok(await _topup_json(c, topup))


# --- админ: зачисление пополнений по выписке ---------------------------------------------------

@routes.get("/api/v1/admin/topups")
async def admin_topups(request: web.Request) -> web.Response:
    c = ctx(request)
    admin_id = require_admin(request)
    status = request.query.get("status", "awaiting")
    if status not in ("awaiting", "paid", "cancelled"):
        status = "awaiting"
    topups = await c.services.wallet.admin_topups(admin_id, status)
    return ok([await _topup_json(c, t) for t in topups])


@routes.post("/api/v1/admin/topups/{id}/confirm")
async def admin_confirm_topup(request: web.Request) -> web.Response:
    c = ctx(request)
    admin_id = require_admin(request)
    fields = Fields(await read_json(request))
    bank_ref = fields.string("bank_ref", required=False, max_len=100)
    fields.check()
    topup = await c.services.wallet.confirm_topup(admin_id, path_id(request), bank_ref)
    return ok(await _topup_json(c, topup))


# --- страница ввода карты для выплат (открывается в браузере, без токена сессии) ---------------

WIDGET_SCRIPT = "https://yookassa.ru/payouts-data/3.1.0/widget.js"
PAGE_STYLE = ("body{font-family:-apple-system,system-ui,Roboto,sans-serif;margin:0;padding:24px;color:#1b1b1f;"
              "background:#fff}main{max-width:480px;margin:0 auto}h1{font-size:22px}p{line-height:1.45}"
              ".muted{color:#666;font-size:14px}button{font-size:17px;padding:14px 20px;border-radius:12px;border:0;"
              "background:#1f6feb;color:#fff;width:100%}#status{margin-top:16px;font-weight:600}")


def _page(body: str, nonce: str, *, widget: bool) -> web.Response:
    script_src = f"'nonce-{nonce}'" + (" https://yookassa.ru" if widget else "")
    csp = (f"default-src 'none'; script-src {script_src}; style-src 'unsafe-inline' https:; img-src https: data:; "
           "font-src https: data:; connect-src 'self' https:; frame-src https:; form-action 'none'; "
           "base-uri 'none'; frame-ancestors 'none'")
    page = (f"<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
            f"<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            f"<title>Карта для выплат — НаСмену</title><style>{PAGE_STYLE}</style></head>"
            f"<body><main>{body}</main></body></html>")
    return web.Response(text=page, content_type="text/html", headers={"Content-Security-Policy": csp})


def _expired_page() -> web.Response:
    return _page("<h1>Ссылка устарела</h1><p>Вернитесь в приложение «НаСмену» и начните привязку карты заново.</p>",
                 secrets.token_urlsafe(12), widget=False)


SEND_JS = """
const statusEl = document.getElementById('status');
async function send(data) {
  statusEl.textContent = 'Сохраняем карту…';
  try {
    const resp = await fetch(location.pathname, {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({payout_token: data.payout_token, first6: data.first6 || '', last4: data.last4 || '',
                            card_type: data.card_type || '', issuer_name: data.issuer_name || ''})});
    if (!resp.ok) throw new Error('bad status');
    document.getElementById('form').style.display = 'none';
    statusEl.textContent = 'Готово! Карта для выплат сохранена. Вернитесь в приложение «НаСмену».';
  } catch (e) {
    statusEl.textContent = 'Не удалось сохранить карту. Попробуйте ещё раз из приложения.';
  }
}
"""


@routes.get("/api/v1/wallet/card-form/{nonce}")
async def card_form(request: web.Request) -> web.Response:
    c = ctx(request)
    method = await c.services.wallet.card_form(request.match_info["nonce"])
    if method is None:
        return _expired_page()
    nonce = secrets.token_urlsafe(16)
    settings = c.services.settings
    intro = ("<h1>Карта для выплат</h1><p>Введите номер карты, на которую будут приходить деньги за смены. "
             "Данные карты принимает платёжный партнёр — ЮKassa, в НаСмену попадают только последние 4 цифры.</p>")
    if method.provider == "yookassa":
        account_id = html.escape(settings.yookassa_payout_account_id or settings.yookassa_shop_id, quote=True)
        body = (intro + f"<div id=\"form\"><div id=\"payout-form\"></div></div><p id=\"status\"></p>"
                f"<script src=\"{WIDGET_SCRIPT}\" nonce=\"{nonce}\"></script>"
                f"<script nonce=\"{nonce}\">{SEND_JS}"
                f"const widget = new window.PayoutsData({{type: 'payout', account_id: {json.dumps(account_id)}, "
                "success_callback: send, error_callback: function () { statusEl.textContent = "
                "'Карту не удалось проверить. Попробуйте другую.'; }});"
                "widget.render('payout-form');</script>")
        return _page(body, nonce, widget=True)
    # fake-провайдер (разработка): одна кнопка вместо виджета
    body = (intro + "<p class=\"muted\">Тестовый режим: настоящая карта не нужна.</p>"
            "<div id=\"form\"><button id=\"fake\">Привязать тестовую карту •• 4477</button></div><p id=\"status\"></p>"
            f"<script nonce=\"{nonce}\">{SEND_JS}"
            "document.getElementById('fake').addEventListener('click', function () {"
            "send({payout_token: 'fake-payout-' + Math.random().toString(36).slice(2, 12), first6: '555555', "
            "last4: '4477', card_type: 'MasterCard', issuer_name: 'Тестовый банк'}); });</script>")
    return _page(body, nonce, widget=False)


@routes.post("/api/v1/wallet/card-form/{nonce}")
async def card_form_submit(request: web.Request) -> web.Response:
    c = ctx(request)
    fields = Fields(await read_json(request))
    token = fields.string("payout_token", max_len=512)
    first6 = fields.string("first6", required=False, max_len=6)
    last4 = fields.string("last4", max_len=4)
    card_type = fields.string("card_type", required=False, max_len=20)
    issuer = fields.string("issuer_name", required=False, max_len=100)
    fields.check()
    method = await c.services.wallet.complete_payout_card(
        request.match_info["nonce"], token=token, last4=last4, first6=first6, card_type=card_type, issuer=issuer)
    if method is None:  # pragma: no cover — сервис бросает NotFoundError
        raise NotFoundError("Ссылка устарела.")
    return ok({"saved": True, "title": method.title})
