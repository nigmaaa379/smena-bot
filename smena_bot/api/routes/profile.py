"""Профиль: регистрация исполнителя или компании, настройки, удаление аккаунта (152-ФЗ)."""
from __future__ import annotations

from datetime import date

from aiohttp import web

from ...regions import is_supported_city
from ...services.validation import clean_bank_name, clean_inn, clean_name, normalize_phone, parse_birth_date
from ..context import ctx
from ..guards import current_user, principal
from ..parsing import Fields, read_json
from ..responses import created, no_content, ok
from ..serializers import me_json

routes = web.RouteTableDef()

ROLES = ("worker", "employer")


async def _me(request: web.Request) -> dict:
    c = ctx(request)
    user_id = principal(request).user_id
    accounts = c.services.accounts
    user = await c.services.users.get(user_id)
    telegram = next((i for i in await accounts.for_user(user_id) if i.provider == "telegram"), None)
    return me_json(user_id, user, c.services.settings, identities=await accounts.for_user(user_id),
                   telegram_id=int(telegram.subject) if telegram else None,
                   prefill=None if user else await _prefill(c, user_id), tz=c.tz)


async def _prefill(c, user_id: int) -> dict:
    """Что уже известно от способов входа: анкета откроется заполненной."""
    data = await c.services.accounts.prefill(user_id)
    birth = data.get("birth_date", "")
    try:
        date.fromisoformat(birth)
    except ValueError:
        birth = ""
    return {"full_name": data.get("full_name", ""), "phone": data.get("phone", ""),
            "email": data.get("email", ""), "birth_date": birth}


@routes.get("/api/v1/me")
async def get_me(request: web.Request) -> web.Response:
    return ok(await _me(request))


def _birth_date(fields: Fields, today: date) -> str:
    """API принимает ISO-дату, сервис бота — ДД.ММ.ГГГГ."""
    raw = fields.string("birth_date", max_len=10)
    if not raw:
        return ""
    try:
        value = date.fromisoformat(raw).strftime("%d.%m.%Y")
    except ValueError:
        fields.fail("birth_date", "Дата в формате ГГГГ-ММ-ДД.")
        return ""
    fields.validate("birth_date", value, lambda v: parse_birth_date(v, today))
    return value


def _city(fields: Fields, name: str = "city") -> str:
    city = fields.string(name, max_len=40)
    if city and not is_supported_city(city):
        fields.fail(name, "Сервис работает только в Крыму, ДНР и ЛНР.")
    return city


@routes.post("/api/v1/me/registration")
async def register(request: web.Request) -> web.Response:
    c = ctx(request)
    user_id = principal(request).user_id
    fields = Fields(await read_json(request))
    role = fields.string("role", max_len=10)
    if role and role not in ROLES:
        fields.fail("role", "worker или employer.")
    if fields.body.get("consent") is not True:
        fields.fail("consent", "Нужно согласие на обработку персональных данных.")
    phone = fields.string("phone", max_len=20)
    fields.validate("phone", phone, normalize_phone)
    city = _city(fields)
    inn = fields.string("inn", max_len=14)
    fields.validate("inn", inn, lambda v: clean_inn(v, person_only=role != "employer"))
    if role == "employer":
        company = fields.string("company_name", max_len=150)
        fields.validate("company_name", company, lambda v: clean_name(v, field="Название компании", max_len=150))
        contact = fields.string("contact_name", max_len=100)
        fields.validate("contact_name", contact, lambda v: clean_name(v, field="Контактное лицо"))
        fields.check()
        user = await c.services.users.register_employer(
            user_id, company_name=company, contact_name=contact, phone=phone, city=city, inn=inn)
        c.notify(c.notifier.employer_registered(user))
    else:
        full_name = fields.string("full_name", max_len=100)
        fields.validate("full_name", full_name, lambda v: clean_name(v, field="ФИО"))
        birth_date = _birth_date(fields, c.services.clock.now().date())
        fields.check()
        await c.services.users.register_worker(
            user_id, full_name=full_name, birth_date=birth_date, phone=phone, city=city, inn=inn)
    return created(await _me(request))


@routes.patch("/api/v1/me")
async def update_me(request: web.Request) -> web.Response:
    c = ctx(request)
    user = await current_user(request)
    fields = Fields(await read_json(request))
    city = _city(fields) if fields.has("city") else None
    notify = fields.boolean("notify_new", required=False)
    bank = fields.string("payout_bank", max_len=60) if fields.has("payout_bank") else None
    if bank is not None:
        if user.is_worker:
            fields.validate("payout_bank", bank, clean_bank_name)
        else:
            fields.fail("payout_bank", "Банк для выплат указывают исполнители.")
    fields.check()
    if city is not None:
        await c.services.users.set_city(user.id, city)
    if notify is not None:
        await c.services.users.set_notify(user.id, notify)
    if bank is not None:
        await c.services.users.set_payout_bank(user.id, bank)
    return ok(await _me(request))


@routes.delete("/api/v1/me")
async def delete_me(request: web.Request) -> web.Response:
    """Отзыв согласия: данные обезличиваются, все сессии приложения закрываются."""
    c = ctx(request)
    user = await current_user(request)
    await c.services.users.delete_account(user.id)
    await c.services.auth.revoke_all(user.id)
    return no_content()
