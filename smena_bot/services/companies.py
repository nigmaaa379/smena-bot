"""Реквизиты компаний-заказчиков: автозаполнение из ЕГРЮЛ/ЕГРИП, проверка счетов, хранение."""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from ..clock import Clock
from ..db import Database
from ..models import Company
from .errors import DomainError, NotFoundError
from .otp import normalize_email
from .registry import BankInfo, CompanyInfo, DisabledRegistry, Registry, RegistryUnavailable
from .validation import (clean_account, clean_bik, clean_corr_account, clean_inn, clean_kpp, clean_name,
                         clean_ogrn, clean_text)

LEGAL_FORMS = {"ooo": "Юрлицо (ООО, АО)", "ip": "Индивидуальный предприниматель"}
SIGNATORY_BASES = {
    "charter": "Устав",
    "power_of_attorney": "Доверенность",
    "egrip": "Запись в ЕГРИП (ИП подписывает сам)",
}
BASES_BY_FORM = {"ooo": ("charter", "power_of_attorney"), "ip": ("egrip", "power_of_attorney")}
FIELDS = ("legal_form", "inn", "kpp", "ogrn", "full_name", "short_name", "legal_address", "signatory_name",
          "signatory_position", "signatory_basis", "signatory_doc", "bik", "bank_name", "account",
          "corr_account", "doc_email")


class CompanyInvalid(DomainError):
    """Ошибки по полям реквизитов — форма подсветит их все сразу."""

    code = "validation_failed"

    def __init__(self, errors: list[dict[str, str]]) -> None:
        super().__init__("Проверьте реквизиты компании.")
        self.errors = errors


@dataclass(frozen=True)
class CompanyDraft:
    legal_form: str = ""
    inn: str = ""
    kpp: str = ""
    ogrn: str = ""
    full_name: str = ""
    short_name: str = ""
    legal_address: str = ""
    signatory_name: str = ""
    signatory_position: str = ""
    signatory_basis: str = ""
    signatory_doc: str = ""
    bik: str = ""
    bank_name: str = ""
    account: str = ""
    corr_account: str = ""
    doc_email: str = ""
    # заполняет сервис после проверки
    source: str = "manual"
    registry_status: str = ""

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> "CompanyDraft":
        return cls(**{name: str(data.get(name) or "").strip()[:400] for name in FIELDS})


class _Errors:
    def __init__(self) -> None:
        self.items: list[dict[str, str]] = []

    def run(self, target: str, fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except DomainError as err:
            self.items.append({"field": target, "message": err.message})
            return ""

    def add(self, field: str, message: str) -> None:
        self.items.append({"field": field, "message": message})

    def has(self, field: str) -> bool:
        return any(e["field"] == field for e in self.items)


def _required(errors: _Errors, field: str, value: str) -> bool:
    if not value:
        errors.add(field, "Обязательное поле.")
        return False
    return True


class CompanyService:
    def __init__(self, db: Database, clock: Clock, registry: Registry | None = None) -> None:
        self.db = db
        self.clock = clock
        self.registry = registry or DisabledRegistry()

    @property
    def lookup_enabled(self) -> bool:
        return not isinstance(self.registry, DisabledRegistry)

    # --- справочники --------------------------------------------------------------
    async def lookup_company(self, raw_inn: str) -> CompanyInfo:
        inn = clean_inn(raw_inn, person_only=False)
        info = await self.registry.find_company(inn)
        if info is None:
            raise NotFoundError("Компания или ИП с таким ИНН не найдены в ЕГРЮЛ/ЕГРИП.")
        return info

    async def lookup_bank(self, raw_bik: str) -> BankInfo:
        bik = clean_bik(raw_bik)
        bank = await self.registry.find_bank(bik)
        if bank is None:
            raise NotFoundError("Банк с таким БИК не найден.")
        return bank

    async def _registry_company(self, inn: str) -> tuple[CompanyInfo | None, bool]:
        """(сведения, справочник ответил). Сбой справочника — не повод не пускать: проверит админ."""
        if not self.lookup_enabled:
            return None, False
        try:
            return await self.registry.find_company(inn), True
        except RegistryUnavailable:
            return None, False

    async def _registry_bank(self, bik: str) -> tuple[BankInfo | None, bool]:
        if not self.lookup_enabled:
            return None, False
        try:
            return await self.registry.find_bank(bik), True
        except RegistryUnavailable:
            return None, False

    # --- проверка -----------------------------------------------------------------
    async def prepare(self, draft: CompanyDraft, *, inn_locked: str | None = None) -> CompanyDraft:
        """Проверяет реквизиты; при доступном справочнике берёт сведения ЕГРЮЛ/ЕГРИП как источник истины."""
        e = _Errors()
        d = draft
        inn = e.run("inn", clean_inn, d.inn, person_only=False) if _required(e, "inn", d.inn) else ""
        if inn and inn_locked is not None and inn != inn_locked:
            e.add("inn", "ИНН компании изменить нельзя — напишите в поддержку.")
            inn = ""
        form = d.legal_form or ("ip" if len(inn) == 12 else "ooo")
        if form not in LEGAL_FORMS:
            e.add("legal_form", "ooo или ip.")
            form = "ooo"
        if inn and (len(inn) == 12) != (form == "ip"):
            e.add("inn", "ИНН ИП — 12 цифр, ИНН юрлица — 10 цифр.")
            inn = ""
        source, status = "manual", ""
        if inn:
            info, answered = await self._registry_company(inn)
            if answered and info is None:
                e.add("inn", "Компания или ИП с таким ИНН не найдены в ЕГРЮЛ/ЕГРИП.")
            elif info is not None and not info.active:
                e.add("inn", f"По данным ЕГРЮЛ/ЕГРИП: {info.status_title.lower()}. Работать можно только "
                             "с действующими компаниями.")
            elif info is not None:
                source, status, form = "registry", info.status, info.legal_form
                d = replace(d, kpp=info.kpp or d.kpp, ogrn=info.ogrn or d.ogrn, full_name=info.full_name,
                            short_name=info.short_name, legal_address=info.legal_address or d.legal_address,
                            signatory_name=d.signatory_name or info.manager_name,
                            signatory_position=d.signatory_position or info.manager_post)
        individual = form == "ip"
        kpp = "" if individual else (e.run("kpp", clean_kpp, d.kpp) if _required(e, "kpp", d.kpp) else "")
        ogrn = e.run("ogrn", clean_ogrn, d.ogrn, individual=individual) if _required(e, "ogrn", d.ogrn) else ""
        full_name = e.run("full_name", clean_text, d.full_name, field="Полное наименование", max_len=300) \
            if _required(e, "full_name", d.full_name) else ""
        short_name = e.run("short_name", clean_text, d.short_name or full_name, field="Краткое наименование",
                           max_len=150) if (d.short_name or full_name) else ""
        address = d.legal_address
        if address or not individual:
            address = e.run("legal_address", clean_text, address, field="Юридический адрес", min_len=5) \
                if _required(e, "legal_address", address) else ""
        position = d.signatory_position or ("Индивидуальный предприниматель" if individual else "")
        signatory = e.run("signatory_name", clean_name, d.signatory_name, field="ФИО подписанта") \
            if _required(e, "signatory_name", d.signatory_name) else ""
        position = e.run("signatory_position", clean_text, position, field="Должность", max_len=100) \
            if _required(e, "signatory_position", position) else ""
        basis = d.signatory_basis or BASES_BY_FORM[form][0]
        if basis not in BASES_BY_FORM[form]:
            e.add("signatory_basis", "Для юрлица — устав или доверенность, для ИП — запись в ЕГРИП или доверенность.")
        doc = ""
        if basis == "power_of_attorney":
            doc = e.run("signatory_doc", clean_text, d.signatory_doc, field="Доверенность", min_len=3, max_len=120) \
                if _required(e, "signatory_doc", d.signatory_doc) else ""
        bik = e.run("bik", clean_bik, d.bik) if _required(e, "bik", d.bik) else ""
        bank_name, corr_raw = d.bank_name, d.corr_account
        if bik:
            bank, answered = await self._registry_bank(bik)
            if answered and (bank is None or not bank.active):
                e.add("bik", "Банк с таким БИК не найден или закрыт.")
            elif bank is not None:
                bank_name = bank.name or bank_name
                corr_raw = bank.corr_account or corr_raw
        bank_name = e.run("bank_name", clean_text, bank_name, field="Банк", max_len=150) \
            if _required(e, "bank_name", bank_name) else ""
        account = corr = ""
        if bik and not e.has("bik"):
            account = e.run("account", clean_account, d.account, bik) if _required(e, "account", d.account) else ""
            corr = e.run("corr_account", clean_corr_account, corr_raw, bik) \
                if _required(e, "corr_account", corr_raw) else ""
        email = e.run("doc_email", normalize_email, d.doc_email) if _required(e, "doc_email", d.doc_email) else ""
        if e.items:
            raise CompanyInvalid(e.items)
        return CompanyDraft(legal_form=form, inn=inn, kpp=kpp, ogrn=ogrn, full_name=full_name,
                            short_name=short_name, legal_address=address, signatory_name=signatory,
                            signatory_position=position, signatory_basis=basis, signatory_doc=doc, bik=bik,
                            bank_name=bank_name, account=account, corr_account=corr, doc_email=email,
                            source=source, registry_status=status)

    # --- хранение -----------------------------------------------------------------
    async def get(self, user_id: int) -> Company | None:
        row = await self.db.fetchone("SELECT * FROM companies WHERE user_id = ?", (user_id,))
        return Company.from_row(row) if row else None

    async def save(self, user_id: int, d: CompanyDraft) -> Company:
        """Сохраняет проверенные (`prepare`) реквизиты и название компании в профиле."""
        now = self.clock.now().isoformat()
        checked = now if d.source == "registry" else None
        values = (d.legal_form, d.inn, d.kpp, d.ogrn, d.full_name, d.short_name, d.legal_address,
                  d.registry_status, d.source, d.signatory_name, d.signatory_position, d.signatory_basis,
                  d.signatory_doc, d.bik, d.bank_name, d.account, d.corr_account, d.doc_email, checked)
        await self.db.conn.execute(
            """INSERT INTO companies (legal_form, inn, kpp, ogrn, full_name, short_name, legal_address,
                      registry_status, source, signatory_name, signatory_position, signatory_basis,
                      signatory_doc, bik, bank_name, account, corr_account, doc_email, checked_at,
                      user_id, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (user_id) DO UPDATE SET
                      legal_form = excluded.legal_form, inn = excluded.inn, kpp = excluded.kpp,
                      ogrn = excluded.ogrn, full_name = excluded.full_name, short_name = excluded.short_name,
                      legal_address = excluded.legal_address, registry_status = excluded.registry_status,
                      source = excluded.source, signatory_name = excluded.signatory_name,
                      signatory_position = excluded.signatory_position,
                      signatory_basis = excluded.signatory_basis, signatory_doc = excluded.signatory_doc,
                      bik = excluded.bik, bank_name = excluded.bank_name, account = excluded.account,
                      corr_account = excluded.corr_account, doc_email = excluded.doc_email,
                      checked_at = COALESCE(excluded.checked_at, companies.checked_at),
                      updated_at = excluded.updated_at""",
            values + (user_id, now, now),
        )
        await self.db.conn.execute(
            "UPDATE users SET company_name = ?, inn = ? WHERE id = ?", (d.short_name, d.inn, user_id))
        await self.db.conn.commit()
        return await self.get(user_id)

    async def anonymize(self, user_id: int) -> None:
        """Отзыв согласия: персональные данные подписанта и контакты стираем; реквизиты юрлица
        (публичные сведения ЕГРЮЛ) остаются для уже заключённых договоров."""
        await self.db.execute(
            """UPDATE companies SET signatory_name = 'Удалено', signatory_doc = '', doc_email = '',
                      full_name = CASE WHEN legal_form = 'ip' THEN 'Удалённый ИП' ELSE full_name END,
                      short_name = CASE WHEN legal_form = 'ip' THEN 'Удалённый ИП' ELSE short_name END
               WHERE user_id = ?""",
            (user_id,),
        )
