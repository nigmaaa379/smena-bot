"""Общие фикстуры безопасной сделки: фейковый провайдер, где оплату «проводит» тест."""
import pytest

from smena_bot.config import Settings
from smena_bot.services.container import Services
from smena_bot.services.payments import FakeProvider
from tests.factories import make_shift

ADMIN = 999


@pytest.fixture
def settings():
    return Settings(bot_token="42:TEST", npd_check="fake", admin_ids=frozenset({ADMIN}), payment_provider="fake",
                    access_ttl_min=30 * 24 * 60, offer_required=0, pricing="flat")


@pytest.fixture
def provider():
    return FakeProvider(auto_succeed=False)


@pytest.fixture
def services(db, clock, settings, provider):
    return Services.build(db, clock, settings, provider=provider)


async def funded_shift(services, provider, employer_id=200, **kw):
    shift = await make_shift(services, employer_id, **kw)
    funding, _ = await services.escrow.start_funding(employer_id, shift.id)
    provider.complete(funding.deposit.provider_payment_id)
    funding, became = await services.escrow.refresh_funding(employer_id, shift.id)
    assert became and funding.shift.funded
    return funding.shift
