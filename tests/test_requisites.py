"""Реквизиты: контрольные суммы, справочники ЕГРЮЛ/БИК (DaData) и клиент ФНС на локальном сервере."""
from datetime import date

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from smena_bot.services.errors import DomainError
from smena_bot.services.npd import FnsNpdChecker, NpdBusy, NpdFailed, SlidingLimit
from smena_bot.services.registry import DadataRegistry, RegistryUnavailable, parse_bank, parse_party
from smena_bot.services.validation import (account_key_ok, clean_account, clean_bik, clean_corr_account, clean_kpp,
                                           clean_ogrn, is_valid_ogrn, with_account_key)

SBER_BIK = "044525225"
SBER_CORR = "30101810400000000225"


def test_account_keys():
    assert account_key_ok(SBER_BIK, SBER_CORR, corr=True)
    good = with_account_key(SBER_BIK, "40702810000000001234")
    assert account_key_ok(SBER_BIK, good) and clean_account(good, SBER_BIK) == good
    bad = good[:-1] + str((int(good[-1]) + 1) % 10)
    with pytest.raises(DomainError, match="не сходится"):
        clean_account(bad, SBER_BIK)
    with pytest.raises(DomainError, match="405"):
        clean_account(with_account_key(SBER_BIK, "30101810000000001234"), SBER_BIK)
    assert clean_corr_account("301 018 104 000 000 002 25", SBER_BIK) == SBER_CORR
    with pytest.raises(DomainError):
        clean_corr_account(SBER_CORR, "044525226")


def test_codes():
    assert clean_bik(" 044525225 ") == SBER_BIK
    for bad in ("04452522", "144525225", "abc"):
        with pytest.raises(DomainError):
            clean_bik(bad)
    assert is_valid_ogrn("1027700132195") and not is_valid_ogrn("1027700132196")
    assert clean_ogrn("304500116000157", individual=True) == "304500116000157"
    with pytest.raises(DomainError, match="ОГРНИП состоит из 15"):
        clean_ogrn("1027700132195", individual=True)
    assert clean_kpp("773601001") == "773601001" and clean_kpp("7736AB001") == "7736AB001"
    with pytest.raises(DomainError):
        clean_kpp("77360100")


PARTY = {
    "inn": "7707083893", "kpp": "773601001", "ogrn": "1027700132195", "type": "LEGAL",
    "name": {"full_with_opf": "ПУБЛИЧНОЕ АКЦИОНЕРНОЕ ОБЩЕСТВО \"СБЕРБАНК РОССИИ\"",
             "short_with_opf": "ПАО СБЕРБАНК"},
    "management": {"name": "Греф Герман Оскарович", "post": "ПРЕЗИДЕНТ, ПРЕДСЕДАТЕЛЬ ПРАВЛЕНИЯ"},
    "state": {"status": "ACTIVE"},
    "address": {"value": "г Москва, ул Вавилова, д 19", "unrestricted_value": "117312, г Москва, ул Вавилова, д 19"},
    "opf": {"short": "ПАО"},
}
IP_PARTY = {
    "inn": "500100732259", "kpp": None, "ogrn": "304500116000157", "type": "INDIVIDUAL",
    "name": {"full_with_opf": "Индивидуальный предприниматель Иванов Иван Иванович",
             "short_with_opf": "ИП Иванов Иван Иванович"},
    "fio": {"surname": "Иванов", "name": "Иван", "patronymic": "Иванович"},
    "state": {"status": "LIQUIDATED"}, "address": {"value": "г Симферополь"},
}


def test_parse_party_and_bank():
    info = parse_party(PARTY)
    assert (info.legal_form, info.kpp, info.short_name, info.active) == ("ooo", "773601001", "ПАО СБЕРБАНК", True)
    assert info.legal_address.startswith("117312") and info.manager_name == "Греф Герман Оскарович"
    ip = parse_party(IP_PARTY)
    assert (ip.legal_form, ip.kpp, ip.ogrn, ip.active, ip.status_title) == \
        ("ip", "", "304500116000157", False, "Ликвидирована")
    assert ip.manager_name == "Иванов Иван Иванович"
    assert parse_party({"inn": "123"}) is None
    bank = parse_bank({"bic": SBER_BIK, "correspondent_account": SBER_CORR,
                       "name": {"payment": "ПАО Сбербанк"}, "state": {"status": "ACTIVE"}})
    assert (bank.name, bank.corr_account, bank.active) == ("ПАО Сбербанк", SBER_CORR, True)


@pytest.fixture
async def fake_upstream():
    """Локальные «DaData» и «ФНС»: проверяем форму запросов и разбор ответов без сети."""
    seen: list[tuple[str, dict, dict]] = []
    replies: dict[str, tuple[int, dict]] = {}

    async def handler(request: web.Request) -> web.Response:
        body = await request.json()
        seen.append((request.path, body, dict(request.headers)))
        status, payload = replies.get(request.path, (200, {"suggestions": []}))
        return web.json_response(payload, status=status)

    app = web.Application()
    app.router.add_post("/{tail:.*}", handler)
    server = TestServer(app)
    await server.start_server()
    yield server, seen, replies
    await server.close()


async def test_dadata_client(fake_upstream):
    server, seen, replies = fake_upstream
    registry = DadataRegistry("secret-key", str(server.make_url("/rs")))
    replies["/rs/findById/party"] = (200, {"suggestions": [{"value": "ПАО СБЕРБАНК", "data": PARTY}]})
    info = await registry.find_company("7707083893")
    assert info.short_name == "ПАО СБЕРБАНК"
    path, body, headers = seen[-1]
    assert body == {"query": "7707083893", "branch_type": "MAIN", "count": 1}
    assert headers["Authorization"] == "Token secret-key"
    replies["/rs/findById/bank"] = (200, {"suggestions": []})
    assert await registry.find_bank(SBER_BIK) is None
    replies["/rs/findById/party"] = (403, {"message": "forbidden"})
    with pytest.raises(RegistryUnavailable):
        await registry.find_company("7707083893")
    # ответ о другом ИНН не принимаем
    replies["/rs/findById/party"] = (200, {"suggestions": [{"data": PARTY}]})
    assert await registry.find_company("7728168971") is None


async def test_fns_client(fake_upstream):
    server, seen, replies = fake_upstream
    url = str(server.make_url("/api/v1/tracker/taxpayer_status"))
    checker = FnsNpdChecker(url, rate_per_min=10)
    replies["/api/v1/tracker/taxpayer_status"] = (200, {"status": True, "message": "является плательщиком НПД"})
    result = await checker.status("500100732259", date(2027, 6, 1))
    assert result.registered is True
    assert seen[-1][1] == {"inn": "500100732259", "requestDate": "2027-06-01"}
    replies["/api/v1/tracker/taxpayer_status"] = (200, {"status": False, "message": "не является"})
    assert (await checker.status("500100732259", date(2027, 6, 1))).registered is False
    replies["/api/v1/tracker/taxpayer_status"] = (422, {"code": "taxpayer.status.service.limited.error"})
    with pytest.raises(NpdBusy):
        await checker.status("500100732259", date(2027, 6, 1))
    replies["/api/v1/tracker/taxpayer_status"] = (500, {"code": "internal"})
    with pytest.raises(NpdFailed):
        await checker.status("500100732259", date(2027, 6, 1))


async def test_fns_client_respects_rate_limit(fake_upstream):
    server, seen, _ = fake_upstream
    checker = FnsNpdChecker(str(server.make_url("/x")), rate_per_min=1)
    with pytest.raises(NpdFailed):  # ответ без status — сбой, но запрос ушёл
        await checker.status("500100732259", date(2027, 6, 1))
    with pytest.raises(NpdBusy):    # второй за минуту — не отправляем вовсе
        await checker.status("500100732259", date(2027, 6, 1))
    assert len(seen) == 1


def test_sliding_limit():
    now = [0.0]
    limit = SlidingLimit(2, 60, clock=lambda: now[0])
    assert limit.try_acquire() and limit.try_acquire() and not limit.try_acquire()
    now[0] = 61
    assert limit.try_acquire()
