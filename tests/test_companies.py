"""Компании: автозаполнение из ЕГРЮЛ/ЕГРИП, проверка реквизитов, модерация перед публикацией смен."""
import pytest

from smena_bot.services.companies import CompanyDraft, CompanyInvalid
from smena_bot.services.container import Services
from smena_bot.services.registry import DisabledRegistry
from smena_bot.services.validation import with_account_key
from tests.factories import BIK, COMPANY_INN, company_body, make_employer

USER = 4242
ADMIN = 999


def form(**company):
    return {"role": "employer", "consent": True, "contact_name": "Анна Смирнова", "phone": "+79787654321",
            "city": "Ялта", "company": company_body(**company)}


def errors(body) -> dict:
    return {d["field"]: d["message"] for d in body["error"]["details"]}


async def test_registry_data_wins_over_form(services):
    draft = await services.companies.prepare(CompanyDraft.from_mapping(
        company_body(full_name="ООО Фальшивка", kpp="111111111", corr_account="")))
    assert draft.source == "registry" and draft.registry_status == "active"
    assert draft.full_name.startswith("ОБЩЕСТВО") and draft.kpp == "770701001"
    assert draft.bank_name == "ТЕСТОВЫЙ БАНК" and draft.corr_account.endswith(BIK[-3:])


async def test_manual_mode_validates_everything(db, clock, settings):
    services = Services.build(db, clock, settings, registry=DisabledRegistry())
    assert not services.companies.lookup_enabled
    draft = await services.companies.prepare(CompanyDraft.from_mapping(company_body()))
    assert draft.source == "manual" and draft.full_name == "ООО «Ромашка»"
    with pytest.raises(CompanyInvalid) as err:
        await services.companies.prepare(CompanyDraft.from_mapping(company_body(
            kpp="1", ogrn="1027700132196", full_name="", legal_address="", bank_name="",
            account="40702810000000000000", signatory_basis="power_of_attorney", doc_email="x@")))
    fields = {e["field"] for e in err.value.errors}
    assert fields == {"kpp", "ogrn", "full_name", "legal_address", "bank_name", "account", "signatory_doc",
                      "doc_email"}


async def test_ip_company(services):
    draft = await services.companies.prepare(CompanyDraft.from_mapping(company_body("500100732259")))
    assert (draft.legal_form, draft.kpp, len(draft.ogrn)) == ("ip", "", 15)
    assert draft.signatory_basis == "egrip" and draft.signatory_position == "Индивидуальный предприниматель"
    with pytest.raises(CompanyInvalid) as err:
        await services.companies.prepare(CompanyDraft.from_mapping(
            company_body("500100732259", signatory_basis="charter")))
    assert err.value.errors[0]["field"] == "signatory_basis"


async def test_inactive_and_unknown_companies_rejected(services):
    services.companies.registry.statuses[COMPANY_INN] = "liquidating"
    with pytest.raises(CompanyInvalid, match="реквизиты") as err:
        await services.companies.prepare(CompanyDraft.from_mapping(company_body()))
    assert "ликвидации" in err.value.errors[0]["message"]
    services.companies.registry.missing.add(COMPANY_INN)
    with pytest.raises(CompanyInvalid) as err:
        await services.companies.prepare(CompanyDraft.from_mapping(company_body()))
    assert "не найдены" in err.value.errors[0]["message"]


async def test_api_register_employer_with_errors(api):
    token = await api.login(USER)
    status, body, _ = await api.post("/api/v1/me/registration",
                                     form(account="40702810000000000001", doc_email=""), token=token)
    assert status == 422
    assert set(errors(body)) == {"company.account", "company.doc_email"}
    body_without = form()
    del body_without["company"]
    status, body, _ = await api.post("/api/v1/me/registration", body_without, token=token)
    assert status == 422 and "company" in errors(body)
    assert await api.context.services.users.get(USER) is None


async def test_api_register_and_update_company(api):
    token = await api.login(USER)
    status, body, _ = await api.post("/api/v1/me/registration", form(), token=token)
    assert status == 201
    company = body["data"]["profile"]["company"]
    assert company["legal_form_title"].startswith("Юрлицо") and company["signatory_basis_title"] == "Устав"
    status, body, _ = await api.get("/api/v1/me/company", token=token)
    assert status == 200 and body["data"]["doc_email"] == "docs@romashka.ru"
    update = company_body(signatory_basis="power_of_attorney", signatory_doc="№ 7 от 01.02.2027",
                          signatory_name="Пётр Иванов", signatory_position="Директор по персоналу",
                          account=with_account_key(BIK, "40702810000000009999"))
    status, body, _ = await api.put("/api/v1/me/company", update, token=token)
    assert status == 200
    company = body["data"]["profile"]["company"]
    assert (company["signatory_name"], company["signatory_doc"]) == ("Пётр Иванов", "№ 7 от 01.02.2027")
    assert company["account"].endswith("9999")
    status, body, _ = await api.put("/api/v1/me/company", company_body("7728168971"), token=token)
    assert status == 422 and "изменить нельзя" in errors(body)["company.inn"]


async def test_bot_employer_fills_requisites_in_app(api):
    services = api.context.services
    await services.users.register_employer(USER, company_name="ООО Ромашка", contact_name="Анна Смирнова",
                                           phone="+79787654321", city="Ялта", inn=COMPANY_INN)
    token = await api.login(USER)
    status, body, _ = await api.get("/api/v1/me/company", token=token)
    assert status == 404
    admin = await api.login(ADMIN)
    status, body, _ = await api.post(f"/api/v1/admin/employers/{USER}/verify", token=admin)
    assert status == 409 and "реквизиты" in body["error"]["message"]
    status, body, _ = await api.put("/api/v1/me/company", company_body(), token=token)
    assert status == 200 and api.notifier.names() == ["employer_registered"]
    _, body, _ = await api.get("/api/v1/admin/employers", token=admin)
    assert body["data"][0]["company"]["account"] == company_body()["account"]
    status, body, _ = await api.post(f"/api/v1/admin/employers/{USER}/verify", token=admin)
    assert status == 200 and body["data"]["verified"] is True and body["data"]["company"]["source"] == "registry"


async def test_worker_cannot_touch_company(api):
    from tests.factories import make_worker

    await make_worker(api.context.services, user_id=USER)
    token = await api.login(USER)
    status, _, _ = await api.get("/api/v1/me/company", token=token)
    assert status == 403
    status, _, _ = await api.put("/api/v1/me/company", company_body(), token=token)
    assert status == 403


async def test_lookups(api):
    token = await api.login(USER)
    status, body, _ = await api.get(f"/api/v1/lookup/company?inn={COMPANY_INN}", token=token)
    assert status == 200 and body["data"]["kpp"] == "770701001" and body["data"]["active"] is True
    status, body, _ = await api.get(f"/api/v1/lookup/bank?bik={BIK}", token=token)
    assert status == 200 and body["data"]["corr_account"].startswith("30101")
    status, body, _ = await api.get("/api/v1/lookup/company?inn=1234567890", token=token)
    assert status == 422
    api.context.services.companies.registry.missing.add(COMPANY_INN)
    status, body, _ = await api.get(f"/api/v1/lookup/company?inn={COMPANY_INN}", token=token)
    assert status == 404
    status, _, _ = await api.get(f"/api/v1/lookup/company?inn={COMPANY_INN}")
    assert status == 401


async def test_lookup_rate_limit_and_disabled(api):
    token = await api.login(USER)
    for _ in range(20):
        await api.get(f"/api/v1/lookup/bank?bik={BIK}", token=token)
    status, body, headers = await api.get(f"/api/v1/lookup/bank?bik={BIK}", token=token)
    assert status == 429 and "Retry-After" in headers
    api.context.services.companies.registry = DisabledRegistry()
    api.context.lookup_limiter._windows.clear()
    status, body, _ = await api.get(f"/api/v1/lookup/company?inn={COMPANY_INN}", token=token)
    assert status == 503 and body["error"]["code"] == "lookup_unavailable"


async def test_unverified_company_cannot_publish(services):
    from smena_bot.services.errors import DomainError
    from tests.factories import make_shift

    await make_employer(services, verified=False)
    with pytest.raises(DomainError):
        await make_shift(services)


async def test_delete_account_anonymizes_signatory(services):
    await make_employer(services)
    await services.users.delete_account(200)
    company = await services.companies.get(200)
    assert (company.signatory_name, company.doc_email) == ("Удалено", "")
    assert company.inn == COMPANY_INN  # реквизиты юрлица остаются для заключённых договоров
