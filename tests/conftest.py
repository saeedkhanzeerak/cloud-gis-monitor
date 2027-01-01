"""Fixtures. Database and Redis tests use real servers, named by two environment variables:

GISMON_TEST_DATABASE_URL   a PostGIS database that may be wiped
GISMON_TEST_REDIS_URL      a Redis database that may be wiped
"""

import os

import httpx
import psycopg
import pytest
import pytest_asyncio
from redis.asyncio import Redis

from gismon.api import create_app
from gismon.config import MonitorConfig, Settings
from gismon.store import History


def need(variable: str) -> str:
    if value := os.environ.get(variable):
        return value
    message = f"{variable} is not set"
    # On CI a missing service must not look like a pass.
    (pytest.fail if os.environ.get("CI") else pytest.skip)(message)


@pytest.fixture
def config() -> MonitorConfig:
    return MonitorConfig.model_validate(
        {
            "defaults": {"interval": 5, "fail_after": 2, "recover_after": 2},
            "nodes": [
                {
                    "id": "db",
                    "name": "Database",
                    "kind": "server",
                    "region": "eu",
                    "lon": 10,
                    "lat": 50,
                    "checks": [
                        {"type": "http", "url": "http://web.test/"},
                        {"type": "disk", "path": "/"},
                    ],
                },
                {
                    "id": "edge-1",
                    "name": "Collector",
                    "kind": "edge",
                    "region": "ap",
                    "lon": 73,
                    "lat": 33,
                    "upstream": "db",
                    "checks": [{"type": "heartbeat", "max_age": 60}],
                },
            ],
        }
    )


@pytest.fixture
def settings() -> Settings:
    return Settings(database_url="postgresql://unused", secret_key="s" * 32)


@pytest_asyncio.fixture
async def redis():
    client = Redis.from_url(need("GISMON_TEST_REDIS_URL"), decode_responses=True)
    await client.flushdb()
    yield client
    await client.aclose()


@pytest.fixture
def database() -> str:
    dsn = need("GISMON_TEST_DATABASE_URL")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET client_min_messages = warning")
        conn.execute("DROP SCHEMA IF EXISTS monitor CASCADE")
        conn.execute("DROP SCHEMA IF EXISTS gis CASCADE")
    return dsn


@pytest_asyncio.fixture
async def history(database, config):
    h = History(database)
    await h.open()
    await h.migrate(config.nodes)
    yield h
    await h.close()


@pytest_asyncio.fixture
async def dead_history():
    """A history whose database does not exist."""
    h = History("postgresql://nobody@127.0.0.1:1/none")
    h.pool.timeout = 0.3
    await h.open()
    yield h
    await h.close()


@pytest.fixture
def client_for(settings, config, redis):
    def make(history: History) -> httpx.AsyncClient:
        app = create_app(settings, config, redis, history)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        return httpx.AsyncClient(transport=transport, base_url="http://monitor.test")

    return make
