"""Профиль: регистрация исполнителя или компании, настройки, удаление аккаунта (152-ФЗ)."""
from __future__ import annotations

from datetime import date

from aiohttp import web

from ...regions import is_supported_city
from ...services.companies import CompanyDraft, CompanyInvalid
from ...services.errors import PermissionDeniedError
from ...services.validation import clean_bank_name, clean_inn, clean_name, normalize_phone, parse_birth_date
from ..context import ctx
from ..guards import current_user, principal
from ..parsing import Fields, read_json
from ..responses import ApiError, created, no_content, ok
from ..serializers import bank_json, company_info_json, company_json, level_json, me_json, subscription_json

routes = web.RouteTableDef()

ROLES = ("worker", "employer")


async def _me(request: web.Request) -> dict:
    c = ctx(request)
    user_id = principal(request).user_id
    accounts = c.services.accounts
    user = await c.services.users.get(user_id)
    telegram = next((i for i in await accounts.for_user(user_id) if i.provider == "telegram"), None)
    company = await c.services.companies.get(user_id) if user and user.is_employer else None
    data = me_json(user_id, user, c.services.settings, identities=await accounts.for_user(user_id),
                   telegram_id=int(telegram.subject) if telegram else None,
                   prefill=None if user else await _prefill(c, user_id), tz=c.tz, company=company)
    documents = c.services.documents
    # Оферта: приложение показывает экран принятия, если accepted = false.
    data["offer"] = await documents.offer_status(user_id) if user else None
    data["documents_awaiting"] = await documents.awaiting_count(user_id) if user else 0
    data["support_unread"] = await c.services.support.unread_count(user_id)
    if user and data["profile"] is not None:
        # Бизнес-модель: уровень исполнителя и мгновенные выплаты, тариф компании.
        if user.is_worker:
            data["profile"]["instant_payouts"] = user.instant_payouts
            data["profile"]["level"] = level_json(await c.services.team.level(user))
        else:
            data["profile"]["tariff"] = subscription_json(c.services.billing.subscription(user), c.tz)
    return data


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
    if role == "employer":
        draft = await _company(c, fields)
        contact = fields.string("contact_name", required=False, max_len=100)
        fields.validate("contact_name", contact, lambda v: clean_name(v, field="Контактное лицо"))
        fields.check()
        user = await c.services.users.register_employer(
            user_id, contact_name=contact or draft.signatory_name, phone=phone, city=city, company=draft)
        c.notify(c.notifier.employer_registered(user))
    else:
        inn = fields.string("inn", max_len=14)
        fields.validate("inn", inn, lambda v: clean_inn(v, person_only=True))
        full_name = fields.string("full_name", max_len=100)
        fields.validate("full_name", full_name, lambda v: clean_name(v, field="ФИО"))
        birth_date = _birth_date(fields, c.services.clock.now().date())
        fields.check()
        await c.services.users.register_worker(
            user_id, full_name=full_name, birth_date=birth_date, phone=phone, city=city, inn=inn)
        await c.services.tax.check(user_id)  # ФНС не ответила — статус «проверяем», досчитает планировщик
    return created(await _me(request))


async def _company(c, fields: Fields, *, inn_locked: str | None = None) -> CompanyDraft | None:
    """Реквизиты из вложенного объекта `company`; ошибки — с полями вида company.bik."""
    raw = fields.body.get("company")
    if not isinstance(raw, dict):
        fields.fail("company", "Заполните реквизиты компании.")
        return None
    try:
        return await c.services.companies.prepare(CompanyDraft.from_mapping(raw), inn_locked=inn_locked)
    except CompanyInvalid as err:
        for item in err.errors:
            fields.fail(f"company.{item['field']}", item["message"])
        return None


def _require_employer(user):
    if not user.is_employer:
        raise PermissionDeniedError("Реквизиты компании заполняют работодатели.")


@routes.get("/api/v1/me/company")
async def get_company(request: web.Request) -> web.Response:
    c = ctx(request)
    user = await current_user(request)
    _require_employer(user)
    company = await c.services.companies.get(user.id)
    if company is None:
        raise ApiError(404, "not_found", "Реквизиты ещё не заполнены.")
    return ok(company_json(company, c.tz))


@routes.put("/api/v1/me/company")
async def put_company(request: web.Request) -> web.Response:
    """Заполнить или обновить реквизиты. ИНН после проверки администратором не меняется."""
    c = ctx(request)
    user = await current_user(request)
    _require_employer(user)
    fields = Fields({"company": await read_json(request)})
    existing = await c.services.companies.get(user.id)
    locked = existing.inn if existing is not None else (user.inn if user.verified else None)
    draft = await _company(c, fields, inn_locked=locked)
    fields.check()
    await c.services.companies.save(user.id, draft)
    if existing is None and not user.verified:
        c.notify(c.notifier.employer_registered(await c.services.users.require(user.id)))
    return ok(await _me(request))


@routes.post("/api/v1/me/tax-check")
async def tax_check(request: web.Request) -> web.Response:
    """Проверить статус самозанятого снова (например, после регистрации в «Мой налог»)."""
    c = ctx(request)
    user = await current_user(request)
    if not user.is_worker:
        raise PermissionDeniedError("Статус самозанятого проверяется у исполнителей.")
    fields = Fields(await read_json(request))
    inn = fields.string("inn", required=False, max_len=14)
    fields.validate("inn", inn, lambda v: clean_inn(v, person_only=True))
    fields.check()
    if inn:
        user = await c.services.tax.set_inn(user.id, clean_inn(inn, person_only=True))
    await c.services.tax.check(user.id, force=False)
    return ok(await _me(request))


def _lookup_allowed(request: web.Request) -> None:
    decision = ctx(request).lookup_limiter.hit(f"u:{principal(request).user_id}")
    if not decision.allowed:
        raise ApiError(429, "rate_limited", "Слишком много запросов. Подождите немного.",
                       headers={"Retry-After": str(decision.reset_s)})


@routes.get("/api/v1/lookup/company")
async def lookup_company(request: web.Request) -> web.Response:
    """Автозаполнение реквизитов по ИНН из ЕГРЮЛ/ЕГРИП."""
    _lookup_allowed(request)
    info = await ctx(request).services.companies.lookup_company(request.query.get("inn", "")[:14])
    return ok(company_info_json(info))


@routes.get("/api/v1/lookup/bank")
async def lookup_bank(request: web.Request) -> web.Response:
    _lookup_allowed(request)
    bank = await ctx(request).services.companies.lookup_bank(request.query.get("bik", "")[:12])
    return ok(bank_json(bank))


@routes.patch("/api/v1/me")
async def update_me(request: web.Request) -> web.Response:
    c = ctx(request)
    user = await current_user(request)
    fields = Fields(await read_json(request))
    city = _city(fields) if fields.has("city") else None
    notify = fields.boolean("notify_new", required=False)
    instant = fields.boolean("instant_payouts", required=False)
    if instant is not None and not user.is_worker:
        fields.fail("instant_payouts", "Мгновенные выплаты — для исполнителей.")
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
    if instant is not None:
        await c.services.users.set_instant_payouts(user.id, instant)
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
    await c.services.push.forget_user(user.id)
    return no_content()
