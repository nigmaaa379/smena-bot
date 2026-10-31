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
