"""Database test fixtures.

One throwaway TimescaleDB container (the same image as docker compose) is
started per test session with testcontainers. Each test gets its own brand-new
database inside it, so every test starts from a truly clean state.

Docker must be running. If it is not, these tests fail with a clear message;
they are never skipped.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import URL
from testcontainers.community.postgres import PostgresContainer

REPO_ROOT = Path(__file__).resolve().parents[2]
TIMESCALE_IMAGE = "timescale/timescaledb:2.32.1-pg16"  # keep in sync with infra/docker-compose.yml
USER = "kalshi_test"
PASSWORD = "kalshi-test-only"  # throwaway container, not a secret

EXPECTED_TABLES = {
    "series", "events", "markets", "orderbook_snapshots", "orderbook_deltas",
    "trades_public", "raw_signals",
    "predictions", "research_notes", "decisions", "orders", "fills", "positions",
    "settlements", "pnl_daily", "model_versions", "bot_state", "audit_log",
}  # fmt: skip
"""The README's "Database tables" list."""


@dataclass(frozen=True)
class Database:
    """A fresh, empty database: an asyncpg URL for Alembic and a sync engine for checks."""

    async_url: str
    engine: Engine

    def alembic_config(self) -> Config:
        config = Config(str(REPO_ROOT / "alembic.ini"))
        # ConfigParser treats % specially; escape it in the URL.
        config.set_main_option("sqlalchemy.url", self.async_url.replace("%", "%%"))
        return config

    def upgrade(self, revision: str = "head") -> None:
        command.upgrade(self.alembic_config(), revision)

    def downgrade(self, revision: str) -> None:
        command.downgrade(self.alembic_config(), revision)

    def tables(self) -> set[str]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT table_name FROM information_schema.tables"
                    " WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
                )
            )
            return {row[0] for row in rows}


@dataclass(frozen=True)
class _Server:
    host: str
    port: int


@pytest.fixture(scope="session")
def db_server() -> Iterator[_Server]:
    container = PostgresContainer(
        TIMESCALE_IMAGE, username=USER, password=PASSWORD, dbname="postgres", driver=None
    )
    try:
        container.start()
    except Exception as exc:  # Docker missing or not running
        pytest.fail(
            "Database tests need Docker (start Docker Desktop) to run a throwaway "
            f"TimescaleDB container: {type(exc).__name__}: {exc}",
            pytrace=False,
        )
    try:
        yield _Server(container.get_container_host_ip(), int(container.get_exposed_port(5432)))
    finally:
        container.stop()


def _url(server: _Server, driver: str, database: str) -> URL:
    return URL.create(
        f"postgresql+{driver}",
        username=USER,
        password=PASSWORD,
        host=server.host,
        port=server.port,
        database=database,
    )


@pytest.fixture
def db_factory(db_server: _Server) -> Iterator[Callable[[], Database]]:
    """Creates brand-new empty databases (no tables, no extension); drops them afterwards."""
    admin = create_engine(_url(db_server, "psycopg", "postgres"), isolation_level="AUTOCOMMIT")
    created: list[tuple[str, Engine]] = []

    def make() -> Database:
        name = f"t_{uuid.uuid4().hex}"
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        engine = create_engine(_url(db_server, "psycopg", name))
        created.append((name, engine))
        async_url = _url(db_server, "asyncpg", name).render_as_string(hide_password=False)
        return Database(async_url=async_url, engine=engine)

    try:
        yield make
    finally:
        for name, engine in created:
            engine.dispose()
            with admin.connect() as conn:
                conn.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture
def empty_db(db_factory: Callable[[], Database]) -> Database:
    """A brand-new database with nothing in it (not even the timescaledb extension)."""
    return db_factory()


@pytest.fixture
def migrated_db(empty_db: Database) -> Database:
    """A fresh database upgraded to the latest migration."""
    empty_db.upgrade("head")
    return empty_db
