"""Push-токены устройств и поддержка: обращения пользователей и ответы администраторов."""
from __future__ import annotations

from aiohttp import web

from ...services.push import InvalidDevice
from ...services.support import MESSAGE_MAX, MESSAGE_MIN, STATUSES, SUBJECT_MAX, TOPICS, Ticket
from ..context import ctx
from ..guards import principal, require_admin
from ..parsing import Fields, path_id, query_int, read_json
from ..responses import ApiError, created, no_content, ok
from ..serializers import iso

routes = web.RouteTableDef()


# --- Устройства ---------------------------------------------------------------------------------------

@routes.post("/api/v1/devices")
async def register_device(request: web.Request) -> web.Response:
    """Приложение присылает токен APNs/FCM/RuStore после разрешения на уведомления и при каждом запуске."""
    c = ctx(request)
    who = principal(request)
    fields = Fields(await read_json(request))
    platform = fields.string("platform", max_len=10)
    token = fields.string("token", max_len=4096)
    environment = fields.string("environment", required=False, max_len=20, default="production")
    app_version = fields.string("app_version", required=False, max_len=40)
    provider = fields.string("provider", required=False, max_len=20)   # fcm | rustore (Android), apns (iOS)
    fields.check()
    try:
        device = await c.services.push.register(who.user_id, platform, token, environment=environment,
                                                app_version=app_version, session_id=who.session_id,
                                                provider=provider)
    except InvalidDevice as err:
        field = "token" if "токен" in err.message else "provider" if "Провайдер" in err.message else "platform"
        raise ApiError(422, "validation_failed", err.message, details=[{"field": field, "message": err.message}])
    return ok({"platform": device.platform, "provider": device.provider, "environment": device.environment,
               "push_enabled": c.services.push.enabled_for(device)})


@routes.delete("/api/v1/devices/{token}")
async def unregister_device(request: web.Request) -> web.Response:
    """Выход из аккаунта или отключение уведомлений: токен больше не получает пуши этого аккаунта."""
    c = ctx(request)
    await c.services.push.unregister(principal(request).user_id, request.match_info.get("token", ""))
    return no_content()


# --- Поддержка: пользователь ---------------------------------------------------------------------------

def message_json(c, message) -> dict:
    return {"id": message.id, "author": message.author, "body": message.body,
            "created_at": iso(message.created_at, c.tz)}


def ticket_json(c, ticket: Ticket, *, full: bool = False) -> dict:
    last = ticket.last_message
    data = {
        "id": ticket.id,
        "topic": ticket.topic,
        "topic_title": ticket.topic_title,
        "subject": ticket.subject,
        "status": ticket.status,
        "status_title": ticket.status_title,
        "unread": ticket.user_unread,
        "booking_id": ticket.booking_id,
        "created_at": iso(ticket.created_at, c.tz),
        "updated_at": iso(ticket.updated_at, c.tz),
        "last_message": message_json(c, last) if last else None,
    }
    if full:
        data["messages"] = [message_json(c, m) for m in ticket.messages]
    return data


def _message_field(fields: Fields, minimum: int = MESSAGE_MIN) -> str:
    body = fields.string("message", max_len=MESSAGE_MAX)
    if body and len(body) < minimum:
        fields.fail("message", f"Опишите вопрос подробнее — от {minimum} символов.")
    return body


@routes.get("/api/v1/support/tickets")
async def list_tickets(request: web.Request) -> web.Response:
    c = ctx(request)
    user_id = principal(request).user_id
    offset = query_int(request, "offset", default=0, min_value=0, max_value=10_000)
    limit = query_int(request, "limit", default=50, min_value=1, max_value=100)
    tickets = await c.services.support.list_for(user_id, offset=offset, limit=limit + 1)
    return ok([ticket_json(c, t) for t in tickets[:limit]],
              meta={"offset": offset, "limit": limit, "has_more": len(tickets) > limit,
                    "unread": await c.services.support.unread_count(user_id)})


@routes.post("/api/v1/support/tickets")
async def create_ticket(request: web.Request) -> web.Response:
    """Обращение доступно и без анкеты: например, если не получается зарегистрироваться."""
    c = ctx(request)
    user_id = principal(request).user_id
    fields = Fields(await read_json(request))
    topic = fields.string("topic", required=False, max_len=20, default="other") or "other"
    if topic not in TOPICS:
        fields.fail("topic", "Выберите тему из списка.")
    subject = fields.string("subject", required=False, max_len=SUBJECT_MAX)
    body = _message_field(fields)
    booking_id = fields.integer("booking_id", min_value=1, max_value=10**12, required=False)
    fields.check()
    ticket = await c.services.support.create(user_id, topic=topic, subject=subject, message=body,
                                             booking_id=booking_id)
    user = await c.services.users.get(user_id)
    c.notify(c.notifier.support_message(ticket, user, ticket.messages[-1], new=True))
    return created(ticket_json(c, ticket, full=True))


@routes.get("/api/v1/support/tickets/{id}")
async def get_ticket(request: web.Request) -> web.Response:
    c = ctx(request)
    ticket = await c.services.support.get_for(principal(request).user_id, path_id(request))
    return ok(ticket_json(c, ticket, full=True))


@routes.post("/api/v1/support/tickets/{id}/messages")
async def add_message(request: web.Request) -> web.Response:
    c = ctx(request)
    user_id = principal(request).user_id
    fields = Fields(await read_json(request))
    body = _message_field(fields, minimum=2)
    fields.check()
    ticket = await c.services.support.reply_as_user(user_id, path_id(request), body)
    user = await c.services.users.get(user_id)
    c.notify(c.notifier.support_message(ticket, user, ticket.messages[-1], new=False))
    return ok(ticket_json(c, ticket, full=True))


@routes.post("/api/v1/support/tickets/{id}/close")
async def close_ticket(request: web.Request) -> web.Response:
    c = ctx(request)
    ticket = await c.services.support.close_by_user(principal(request).user_id, path_id(request))
    return ok(ticket_json(c, ticket, full=True))


# --- Поддержка: администратор --------------------------------------------------------------------------

async def admin_ticket_json(c, ticket: Ticket, *, full: bool = False) -> dict:
    data = ticket_json(c, ticket, full=full)
    user = await c.services.users.get(ticket.user_id)
    data["user"] = {"id": ticket.user_id, "name": user.display_name if user else "Без анкеты",
                    "role": user.role if user else None, "phone": user.phone if user else None}
    return data


@routes.get("/api/v1/admin/support")
async def admin_tickets(request: web.Request) -> web.Response:
    require_admin(request)
    c = ctx(request)
    status = request.query.get("status", "open")
    tickets = await c.services.support.admin_list(status if status in STATUSES else None)
    return ok([await admin_ticket_json(c, t) for t in tickets],
              meta={"open": await c.services.support.open_count()})


@routes.get("/api/v1/admin/support/{id}")
async def admin_ticket(request: web.Request) -> web.Response:
    require_admin(request)
    c = ctx(request)
    return ok(await admin_ticket_json(c, await c.services.support.admin_get(path_id(request)), full=True))


@routes.post("/api/v1/admin/support/{id}/reply")
async def admin_reply(request: web.Request) -> web.Response:
    admin_id = require_admin(request)
    c = ctx(request)
    fields = Fields(await read_json(request))
    body = _message_field(fields, minimum=2)
    fields.check()
    ticket = await c.services.support.reply_as_support(admin_id, path_id(request), body)
    c.notify(c.notifier.support_reply(ticket, ticket.messages[-1]))
    return ok(await admin_ticket_json(c, ticket, full=True))


@routes.post("/api/v1/admin/support/{id}/close")
async def admin_close(request: web.Request) -> web.Response:
    require_admin(request)
    c = ctx(request)
    return ok(await admin_ticket_json(c, await c.services.support.close_by_support(path_id(request)), full=True))
