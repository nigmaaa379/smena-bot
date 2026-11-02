"""Профиль через API: регистрация, настройки, удаление аккаунта."""
from tests.factories import PERSON_INN, company_body, make_employer, make_shift, make_worker

USER = 4242

WORKER_FORM = {"role": "worker", "consent": True, "full_name": "Иван Петров", "birth_date": "2001-03-05",
               "phone": "8 (978) 123-45-67", "city": "Мариуполь", "inn": PERSON_INN}
EMPLOYER_FORM = {"role": "employer", "consent": True, "contact_name": "Анна Смирнова",
                 "phone": "+79787654321", "city": "Ялта", "company": company_body()}


async def test_me_requires_login(api):
    status, body, _ = await api.get("/api/v1/me")
    assert status == 401 and body["error"]["code"] == "unauthorized"


async def test_me_for_new_user_and_admin(api):
    token = await api.login(USER)
    status, body, _ = await api.get("/api/v1/me", token=token)
    assert status == 200
    data = body["data"]
    assert {k: data[k] for k in ("user_id", "telegram_id", "is_admin", "registered", "profile")} == {
        "user_id": USER, "telegram_id": USER, "is_admin": False, "registered": False, "profile": None}
    assert [i["provider"] for i in data["identities"]] == ["telegram"]
    assert data["identities"][0]["removable"] is False
    assert data["prefill"] == {"full_name": "", "phone": "", "email": "", "birth_date": ""}
    admin = await api.login(999)
    _, body, _ = await api.get("/api/v1/me", token=admin)
    assert body["data"]["is_admin"] is True


async def test_register_worker(api):
    token = await api.login(USER)
    status, body, _ = await api.post("/api/v1/me/registration", WORKER_FORM, token=token)
    assert status == 201
    profile = body["data"]["profile"]
    assert profile["role"] == "worker" and profile["phone"] == "+79781234567"
    assert profile["region"] == "ДНР" and profile["birth_date"] == "2001-03-05"
    assert profile["inn_masked"] == "••••••••2259" and PERSON_INN not in str(body)
    assert profile["max_strikes"] == 3 and profile["notify_new"] is True
    status, body, _ = await api.post("/api/v1/me/registration", WORKER_FORM, token=token)
    assert status == 409 and body["error"]["code"] == "conflict"


async def test_register_reports_every_invalid_field(api):
    token = await api.login(USER)
    form = {**WORKER_FORM, "consent": False, "inn": "123", "phone": "12345", "birth_date": "2015-01-01",
            "city": "Москва", "full_name": "И"}
    status, body, _ = await api.post("/api/v1/me/registration", form, token=token)
    assert status == 422
    fields = {d["field"]: d["message"] for d in body["error"]["details"]}
    assert set(fields) == {"consent", "inn", "phone", "birth_date", "city", "full_name"}
    assert "18" in fields["birth_date"]
    assert await api.context.services.users.get(USER) is None


async def test_register_employer_notifies_admins(api):
    token = await api.login(USER)
    status, body, _ = await api.post("/api/v1/me/registration", EMPLOYER_FORM, token=token)
    assert status == 201
    profile = body["data"]["profile"]
    assert profile["role"] == "employer" and profile["verified"] is False
    # название — из ЕГРЮЛ (фейковый справочник), а не из формы
    assert profile["display_name"] == 'ООО "РОМАШКА-3893"' and profile["birth_date"] is None
    assert profile["company"]["source"] == "registry" and profile["company"]["kpp"] == "770701001"
    assert profile["tax"] is None
    assert api.notifier.names() == ["employer_registered"]


async def test_update_settings(api):
    token = await api.login(USER)
    await api.post("/api/v1/me/registration", WORKER_FORM, token=token)
    status, body, _ = await api.patch("/api/v1/me", {"city": "Ялта", "notify_new": False, "payout_bank": "Сбербанк"},
                                      token=token)
    assert status == 200
    profile = body["data"]["profile"]
    assert (profile["city"], profile["region"], profile["notify_new"], profile["payout_bank"]) == \
        ("Ялта", "Крым", False, "Сбербанк")
    status, body, _ = await api.patch("/api/v1/me", {"payout_bank": "2202 2002 0000 0000"}, token=token)
    assert status == 422 and body["error"]["details"][0]["field"] == "payout_bank"
    status, body, _ = await api.patch("/api/v1/me", {"city": "Киев"}, token=token)
    assert status == 422


async def test_employer_cannot_set_bank(api):
    token = await api.login(USER)
    await api.post("/api/v1/me/registration", EMPLOYER_FORM, token=token)
    status, body, _ = await api.patch("/api/v1/me", {"payout_bank": "Сбербанк"}, token=token)
    assert status == 422


async def test_unregistered_user_cannot_patch(api):
    token = await api.login(USER)
    status, body, _ = await api.patch("/api/v1/me", {"city": "Ялта"}, token=token)
    assert status == 403 and body["error"]["code"] == "registration_required"


async def test_delete_account_revokes_sessions(api):
    token = await api.login(USER)
    other = await api.login(USER)
    await api.post("/api/v1/me/registration", WORKER_FORM, token=token)
    status, _, _ = await api.delete("/api/v1/me", token=token)
    assert status == 204
    assert await api.context.services.users.get(USER) is None
    for t in (token, other):
        status, _, _ = await api.get("/api/v1/me", token=t)
        assert status == 401


async def test_delete_blocked_by_active_booking(api):
    services = api.context.services
    await make_employer(services)
    await make_worker(services, user_id=USER)
    shift = await make_shift(services)
    await services.bookings.book(USER, shift.id)
    token = await api.login(USER)
    status, body, _ = await api.delete("/api/v1/me", token=token)
    assert status == 409 and "активные смены" in body["error"]["message"]


async def test_bot_account_is_shared_with_app(api):
    await make_worker(api.context.services, user_id=USER, city="Керчь")
    token = await api.login(USER)
    _, body, _ = await api.get("/api/v1/me", token=token)
    assert body["data"]["registered"] is True and body["data"]["profile"]["city"] == "Керчь"
