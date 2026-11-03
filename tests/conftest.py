from datetime import datetime

import pytest

from smena_bot.clock import FixedClock
from smena_bot.db import Database

NOW = datetime(2027, 6, 1, 9, 0)


@pytest.fixture
async def db():
    database = Database(":memory:")
    await database.connect()
    yield database
    await database.close()


@pytest.fixture
def clock():
    return FixedClock(NOW)

from smena_bot.config import Settings
from smena_bot.services.container import Services


@pytest.fixture
def settings():
    # access-токен живёт долго: тесты двигают часы на дни вперёд; короткий срок проверяется отдельно
    return Settings(bot_token="42:TEST", admin_ids=frozenset({999}), access_ttl_min=30 * 24 * 60,
                    email_sender="fake", sms_sender="fake", oauth_fake=1, apple_fake=1,
                    public_url="http://testserver", npd_check="fake", registry_fake=1, offer_required=0,
                    early_access_min=0, payout_delay_h=0)


@pytest.fixture
def services(db, clock, settings):
    return Services.build(db, clock, settings)


@pytest.fixture
def harness(services):
    from tests.harness import Harness

    return Harness(services)


@pytest.fixture(autouse=True)
def fast_broadcast(monkeypatch):
    from smena_bot.bot.handlers import notifications

    monkeypatch.setattr(notifications, "BROADCAST_DELAY_S", 0)


@pytest.fixture
async def api(services):
    from tests.api_client import ApiClient

    client = await ApiClient.start(services)
    yield client
    await client.close()
