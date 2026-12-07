"""API test fixtures: a migrated database, a Redis container and a logged-in client.

The app runs inside Starlette's TestClient, so requests, the WebSocket and the
database connections share one event loop.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from redis import Redis as SyncRedis
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import create_async_engine
from testcontainers.community.redis import RedisContainer

from api.app import create_app
from api.auth import SessionSigner
from api.config import ApiSettings
from api.deps import Resources
from common.bus import RedisPublisher
from common.config import Settings
from common.enums import KalshiEnv, Mode
from tests.db.conftest import Database, db_factory, db_server, empty_db, migrated_db

__all__ = ["db_factory", "db_server", "empty_db", "migrated_db"]

REDIS_IMAGE = "redis:8.12.0-alpine"  # keep in sync with infra/docker-compose.yml
NOW = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
PASSWORD = "test-password-123"
SECRET = "test-session-secret-not-a-real-one-0123456789"
ORIGIN = "http://localhost:3000"


@pytest.fixture(scope="session")
def redis_server() -> Iterator[str]:
    container = RedisContainer(REDIS_IMAGE)
    try:
        container.start()
    except Exception as exc:  # Docker missing or not running
        pytest.fail(f"Redis tests need Docker: {type(exc).__name__}: {exc}", pytrace=False)
    try:
        host, port = container.get_container_host_ip(), container.get_exposed_port(6379)
        yield f"redis://{host}:{port}/0"
    finally:
        container.stop()


@pytest.fixture
def redis_url(redis_server: str) -> str:
    """The Redis URL, emptied before each test."""
    client = SyncRedis.from_url(redis_server)
    client.flushdb()
    client.close()
    return redis_server


def _settings(mode: Mode, public_demo: bool) -> Settings:
    real_orders: dict[str, object] = {}
    if mode in (Mode.DEMO, Mode.LIVE):  # never used to trade here; settings just require them
        real_orders = {
            "kalshi_env": KalshiEnv.PROD if mode is Mode.LIVE else KalshiEnv.DEMO,
            "kalshi_key_id": "unused-in-tests",
            "kalshi_private_key_path": Path("unused-in-tests.pem"),
        }
    return Settings(mode=mode, dashboard_public_demo=public_demo, **real_orders)  # type: ignore[arg-type]


@dataclass
class Api:
    client: TestClient
    resources: Resources
    db: Database
    redis_url: str
    clock: list[datetime]

    def login(self) -> str:
        response = self.client.post("/auth/login", json={"password": PASSWORD})
        assert response.status_code == 200, response.text
        return str(response.headers["X-Session-Token"])


ApiFactory = Callable[..., Api]


@pytest.fixture
def api_factory(migrated_db: Database, redis_url: str) -> Iterator[ApiFactory]:
    clients: list[TestClient] = []

    def make(mode: Mode = Mode.PAPER, public_demo: bool = False) -> Api:
        clock = [NOW]
        redis = Redis.from_url(redis_url)
        resources = Resources(
            settings=_settings(mode, public_demo),
            api=ApiSettings(password=PASSWORD, session_secret=SECRET),  # type: ignore[arg-type]
            engine=create_async_engine(migrated_db.async_url),
            redis=redis,
            publisher=RedisPublisher(redis),
            signer=SessionSigner(SECRET, timedelta(hours=12)),
            clock=lambda: clock[0],
        )
        client = TestClient(create_app(resources), base_url="http://testserver")
        client.__enter__()
        clients.append(client)
        return Api(client, resources, migrated_db, redis_url, clock)

    try:
        yield make
    finally:
        for client in clients:
            client.__exit__(None, None, None)


@pytest.fixture
def api(api_factory: ApiFactory) -> Api:
    """An API in paper mode, not logged in."""
    return api_factory()


@pytest.fixture
def authed(api: Api) -> Api:
    """An API in paper mode with a logged-in client (session cookie set)."""
    api.login()
    return api
