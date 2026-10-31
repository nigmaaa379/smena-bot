"""Помощники для создания тестовых данных."""
PERSON_INN = "500100732259"
COMPANY_INN = "7707083893"


async def make_worker(services, user_id=100, city="Симферополь", **kw):
    data = dict(full_name="Иван Петров", birth_date="05.03.2001", phone="+79781234567",
                city=city, inn=PERSON_INN)
    data.update(kw)
    return await services.users.register_worker(user_id, **data)


async def make_employer(services, user_id=200, city="Симферополь", verified=True, **kw):
    data = dict(company_name="ООО Ромашка", contact_name="Анна Смирнова", phone="+79787654321",
                city=city, inn=COMPANY_INN)
    data.update(kw)
    user = await services.users.register_employer(user_id, **data)
    if verified:
        user = await services.users.verify_employer(user_id)
    return user
