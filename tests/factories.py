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
