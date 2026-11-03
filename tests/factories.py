"""Помощники для создания тестовых данных."""
PERSON_INN = "500100732259"
COMPANY_INN = "7707083893"


async def make_worker(services, user_id=100, city="Симферополь", **kw):
    data = dict(full_name="Иван Петров", birth_date="05.03.2001", phone="+79781234567",
                city=city, inn=PERSON_INN)
    data.update(kw)
    await services.users.register_worker(user_id, **data)
    return await services.tax.check(user_id)


BIK = "044525225"
ACCOUNT = "40702810938000012345"  # ключ проставляется под БИК в company_body


def company_body(inn=COMPANY_INN, **kw) -> dict:
    from smena_bot.services.validation import with_account_key

    ip = len(inn) == 12
    # полный набор — подходит и без справочника (ручной ввод); со справочником часть полей заменится
    data = dict(legal_form="ip" if ip else "ooo", inn=inn, signatory_name="Анна Смирнова",
                kpp="" if ip else "773601001", ogrn="304500116000157" if ip else "1027700132195",
                full_name="Индивидуальный предприниматель Новиков Пётр" if ip else "ООО «Ромашка»",
                short_name="ИП Новиков" if ip else "ООО Ромашка",
                legal_address="295000, Республика Крым, г. Симферополь, ул. Киевская, д. 1",
                bank_name="ПАО Сбербанк", corr_account="30101810400000000225",
                signatory_position="" if ip else "Генеральный директор",
                signatory_basis="egrip" if ip else "charter", bik=BIK,
                account=with_account_key(BIK, ACCOUNT), doc_email="docs@romashka.ru")
    data.update(kw)
    return data


async def make_employer(services, user_id=200, city="Симферополь", verified=True, company=None, **kw):
    from dataclasses import replace

    from smena_bot.services.companies import CompanyDraft

    inn = kw.pop("inn", COMPANY_INN)
    name = kw.pop("company_name", None) or ("ИП Новиков" if len(inn) == 12 else "ООО Ромашка")
    draft = await services.companies.prepare(CompanyDraft.from_mapping(company or company_body(inn)))
    if company is None:
        draft = replace(draft, short_name=name)  # фейковый справочник даёт своё название
    data = dict(contact_name="Анна Смирнова", phone="+79787654321", city=city, company=draft)
    data.update(kw)
    user = await services.users.register_employer(user_id, **data)
    if verified:
        user = await services.users.verify_employer(user_id)
    return user


SIMF = (44.952, 34.102)  # центр Симферополя


async def make_shift(services, employer_id=200, *, start=None, hours=8, pay=2500, slots=2,
                     city="Симферополь", coords=SIMF, category="warehouse", title="Сборщик заказов"):
    from datetime import timedelta

    from smena_bot.services.shifts import ShiftDraft

    start = start or services.clock.now() + timedelta(days=1)
    draft = ShiftDraft(title=title, category=category, city=city, address="ул. Киевская, 1",
                       lat=coords[0], lon=coords[1], starts_at=start,
                       ends_at=start + timedelta(hours=hours), pay=pay, slots=slots)
    return await services.shifts.create(employer_id, draft)
