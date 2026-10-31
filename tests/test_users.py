import pytest

from smena_bot.services.errors import DomainError
from tests.factories import make_employer, make_worker


async def test_register_worker(services):
    user = await make_worker(services, full_name="  Иван  Петров ", phone="8 978 123 45 67")
    assert user.is_worker
    assert user.full_name == "Иван Петров"
    assert user.phone == "+79781234567"
    assert user.region == "Крым"
    assert user.birth_date == "2001-03-05"


async def test_worker_in_mariupol_belongs_to_dnr(services):
    user = await make_worker(services, city="Мариуполь")
    assert user.region == "ДНР"


async def test_cannot_register_twice(services):
    await make_worker(services)
    with pytest.raises(DomainError):
        await make_worker(services)


async def test_unsupported_city_rejected(services):
    with pytest.raises(DomainError):
        await make_worker(services, city="Москва")


async def test_minor_rejected(services):
    with pytest.raises(DomainError):
        await make_worker(services, birth_date="01.01.2015")
    assert await services.users.get(100) is None


async def test_employer_requires_verification(services):
    employer = await make_employer(services, verified=False)
    assert employer.is_employer and not employer.verified
    pending = await services.users.list_unverified_employers()
    assert [u.id for u in pending] == [200]
    verified = await services.users.verify_employer(200)
    assert verified.verified
    assert await services.users.list_unverified_employers() == []


async def test_cannot_verify_worker(services):
    await make_worker(services)
    with pytest.raises(DomainError):
        await services.users.verify_employer(100)


async def test_strikes_block_after_limit(services):
    await make_worker(services)
    for _ in range(2):
        user = await services.users.add_strike(100)
        assert not user.blocked
    user = await services.users.add_strike(100)
    assert user.strikes == 3 and user.blocked
    user = await services.users.set_blocked(100, False)
    assert not user.blocked and user.strikes == 0


async def test_workers_for_city_respects_notify_flag(services):
    await make_worker(services, user_id=1)
    await make_worker(services, user_id=2)
    await make_worker(services, user_id=3, city="Донецк")
    await services.users.set_notify(2, False)
    assert await services.users.worker_ids_for_city("Симферополь") == [1]
