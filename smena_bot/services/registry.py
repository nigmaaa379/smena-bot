"""Сведения о компаниях и банках: ЕГРЮЛ/ЕГРИП и справочник БИК через DaData.

Без ключа DaData автозаполнение выключено — реквизиты вводятся вручную и проверяются
администратором при модерации. Для разработки и тестов есть детерминированный фейк."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Protocol

import aiohttp

from ..config import Settings
from .errors import DomainError
from .validation import is_valid_inn, is_valid_ogrn, with_account_key

log = logging.getLogger(__name__)

TIMEOUT_S = 8
# Статусы ЕГРЮЛ/ЕГРИП в DaData: работать можно только с действующими
ACTIVE = "active"
STATUS_TITLES = {
    "active": "Действующая",
    "liquidating": "В процессе ликвидации",
    "liquidated": "Ликвидирована",
    "bankrupt": "Банкротство",
    "reorganizing": "В процессе реорганизации",
}


class RegistryUnavailable(DomainError):
    """Справочник не настроен или не ответил — реквизиты можно ввести вручную."""

    code = "lookup_unavailable"


@dataclass(frozen=True)
class CompanyInfo:
    legal_form: str                 # ooo — юрлицо, ip — индивидуальный предприниматель
    inn: str
    kpp: str
    ogrn: str                       # ОГРН или ОГРНИП
    full_name: str                  # полное наименование с ОПФ / «Индивидуальный предприниматель ФИО»
    short_name: str                 # «ООО «Ромашка»» / «ИП Иванов И. И.»
    legal_address: str
    status: str                     # active, liquidating, liquidated, bankrupt, reorganizing
    manager_name: str = ""          # руководитель (для ИП — сам предприниматель)
    manager_post: str = ""

    @property
    def active(self) -> bool:
        return self.status == ACTIVE

    @property
    def status_title(self) -> str:
        return STATUS_TITLES.get(self.status, self.status)


@dataclass(frozen=True)
class BankInfo:
    bik: str
    name: str
    corr_account: str
    active: bool = True


class Registry(Protocol):
    name: str

    async def find_company(self, inn: str) -> CompanyInfo | None: ...
    async def find_bank(self, bik: str) -> BankInfo | None: ...


class DisabledRegistry:
    name = ""

    async def find_company(self, inn: str) -> CompanyInfo | None:
        raise RegistryUnavailable("Автозаполнение по ИНН недоступно — заполните реквизиты вручную.")

    async def find_bank(self, bik: str) -> BankInfo | None:
        raise RegistryUnavailable("Поиск банка по БИК недоступен — заполните реквизиты вручную.")


def _opf_short(data: dict) -> str:
    opf = data.get("opf") or {}
    return str(opf.get("short") or "").strip()


def parse_party(data: dict) -> CompanyInfo | None:
    """Ответ DaData findById/party → CompanyInfo. Неполные записи отбрасываем."""
    inn = str(data.get("inn") or "")
    if not is_valid_inn(inn):
        return None
    individual = data.get("type") == "INDIVIDUAL"
    names = data.get("name") or {}
    state = data.get("state") or {}
    address = data.get("address") or {}
    management = data.get("management") or {}
    fio = data.get("fio") or {}
    person = " ".join(str(fio.get(k) or "").strip() for k in ("surname", "name", "patronymic")).strip()
    full = str(names.get("full_with_opf") or "").strip()
    short = str(names.get("short_with_opf") or "").strip() or full
    if individual:
        full = full or f"Индивидуальный предприниматель {person}".strip()
        short = short or f"ИП {person}".strip()
    if not full:
        return None
    ogrn = str(data.get("ogrn") or "")
    return CompanyInfo(
        legal_form="ip" if individual else "ooo",
        inn=inn,
        kpp="" if individual else str(data.get("kpp") or ""),
        ogrn=ogrn if is_valid_ogrn(ogrn) else "",
        full_name=full[:300],
        short_name=short[:150],
        legal_address=str(address.get("unrestricted_value") or address.get("value") or "").strip()[:300],
        status=str(state.get("status") or "").lower() or ACTIVE,
        manager_name=(person if individual else str(management.get("name") or "").strip())[:100],
        manager_post=("Индивидуальный предприниматель" if individual
                      else str(management.get("post") or "").strip())[:100],
    )


def parse_bank(data: dict) -> BankInfo | None:
    bik = str(data.get("bic") or "")
    if len(bik) != 9:
        return None
    names = data.get("name") or {}
    name = str(names.get("payment") or names.get("short") or "").strip()
    state = data.get("state") or {}
    return BankInfo(bik=bik, name=name[:150], corr_account=str(data.get("correspondent_account") or ""),
                    active=str(state.get("status") or "ACTIVE").upper() == "ACTIVE")


class DadataRegistry:
    """suggestions.dadata.ru: findById/party (ЕГРЮЛ/ЕГРИП) и findById/bank (справочник БИК)."""

    name = "dadata"

    def __init__(self, api_key: str, base_url: str = "https://suggestions.dadata.ru/suggestions/api/4_1/rs") -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")

    async def _find(self, kind: str, body: dict[str, Any]) -> dict | None:
        headers = {"Authorization": f"Token {self.api_key}", "Accept": "application/json"}
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT_S)) as http:
                async with http.post(f"{self.base_url}/findById/{kind}", json=body, headers=headers) as resp:
                    status = resp.status
                    payload = await resp.json(content_type=None) if status == 200 else None
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
            log.warning("dadata %s failed: %s", kind, type(err).__name__)
            raise RegistryUnavailable("Справочник ЕГРЮЛ не ответил — попробуйте ещё раз или заполните вручную.") from None
        if status != 200 or not isinstance(payload, dict):
            log.warning("dadata %s rejected: %s", kind, status)
            raise RegistryUnavailable("Справочник ЕГРЮЛ недоступен — заполните реквизиты вручную.")
        suggestions = payload.get("suggestions") or []
        if not suggestions or not isinstance(suggestions[0], dict):
            return None
        return suggestions[0].get("data") or None

    async def find_company(self, inn: str) -> CompanyInfo | None:
        data = await self._find("party", {"query": inn, "branch_type": "MAIN", "count": 1})
        info = parse_party(data) if data else None
        return info if info and info.inn == inn else None

    async def find_bank(self, bik: str) -> BankInfo | None:
        data = await self._find("bank", {"query": bik, "count": 1})
        bank = parse_bank(data) if data else None
        return bank if bank and bank.bik == bik else None


def _fake_ogrn(seed: str, length: int) -> str:
    body = (seed * 3)[: length - 1]
    body = ("1" + body[1:]) if length == 13 else ("3" + body[1:])
    mod = 11 if length == 13 else 13
    return body + str(int(body) % mod % 10)


@dataclass
class FakeRegistry:
    """Для разработки: любой корректный ИНН — действующая компания, любой БИК — «Тестовый банк».
    Тесты управляют исключениями через `missing` и `statuses`."""

    name: str = "fake"
    missing: set[str] = field(default_factory=set)
    statuses: dict[str, str] = field(default_factory=dict)
    calls: int = 0

    async def find_company(self, inn: str) -> CompanyInfo | None:
        self.calls += 1
        if inn in self.missing or not is_valid_inn(inn):
            return None
        status = self.statuses.get(inn, ACTIVE)
        if len(inn) == 12:
            return CompanyInfo(
                legal_form="ip", inn=inn, kpp="", ogrn=_fake_ogrn(inn, 15),
                full_name="Индивидуальный предприниматель Иванов Иван Иванович",
                short_name="ИП Иванов Иван Иванович", legal_address="Республика Крым, г Симферополь",
                status=status, manager_name="Иванов Иван Иванович", manager_post="Индивидуальный предприниматель",
            )
        return CompanyInfo(
            legal_form="ooo", inn=inn, kpp=inn[:4] + "01001", ogrn=_fake_ogrn(inn, 13),
            full_name=f"ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ \"РОМАШКА-{inn[-4:]}\"",
            short_name=f"ООО \"РОМАШКА-{inn[-4:]}\"",
            legal_address="295000, Республика Крым, г Симферополь, ул Киевская, д 1",
            status=status, manager_name="Смирнова Анна Сергеевна", manager_post="Генеральный директор",
        )

    async def find_bank(self, bik: str) -> BankInfo | None:
        self.calls += 1
        if bik in self.missing or len(bik) != 9 or not bik.isdigit():
            return None
        corr = with_account_key(bik, "30101810" + "0" + "00000000" + bik[-3:], corr=True)
        return BankInfo(bik=bik, name="ТЕСТОВЫЙ БАНК", corr_account=corr)


def build_registry(settings: Settings) -> Registry:
    if settings.dadata_api_key:
        return DadataRegistry(settings.dadata_api_key, settings.dadata_url)
    if settings.registry_fake:
        return FakeRegistry()
    return DisabledRegistry()
