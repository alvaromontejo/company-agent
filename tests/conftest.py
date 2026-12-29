from contextlib import closing

import pytest

from company_agent.agents.ceo import pilot_plan
from company_agent.config import Config
from company_agent.core.planner import persist_plan
from company_agent.core.tick_engine import TickEngine
from company_agent.db.connection import connect, initialize
from company_agent.llm.mock import MockProvider
from company_agent.llm.routing import Router


@pytest.fixture
def db(tmp_path):
    with closing(connect(tmp_path / "test.sqlite3")) as db:
        initialize(db)
        yield db


@pytest.fixture
def pilot(db):
    persist_plan(db, pilot_plan())
    return db


@pytest.fixture
def mock():
    return MockProvider()


@pytest.fixture
def now():
    return [1_700_000_000]


@pytest.fixture
def engine(pilot, mock, now):
    return TickEngine(
        pilot,
        router=Router({"mock-v1": (mock, 100), "mock-pro": (mock, 180)}),
        config=Config(allow_mock_ceo=True),
        clock=lambda: now[0],
    )
