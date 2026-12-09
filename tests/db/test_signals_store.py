"""The signals service's PostgresSignalStore against a migrated database (WP1.2)."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from common.bus import InMemoryPublisher
from common.db.models import RawSignalRow
from common.enums import Mode
from signals.nws import StationDirectory
from signals.providers import GridpointForecastProvider, ObservationProvider
from signals.service import SignalsService
from signals.store import PostgresSignalStore
from tests.db.conftest import Database
from tests.fake_nws import STATIONS, FakeNws, gridpoint_properties, observation_properties

pytestmark = pytest.mark.integration

T0 = datetime(2026, 12, 6, 18, 0, tzinfo=UTC)


def _fake() -> FakeNws:
    fake = FakeNws()
    fake.gridpoints[STATIONS["KNYC"].gridpoint] = gridpoint_properties(T0, T0)
    fake.observations["KNYC"] = [
        observation_properties("KNYC", T0 - timedelta(minutes=m)) for m in (9, 69)
    ]
    return fake


async def _run(db: Database, fake: FakeNws, now: datetime) -> list[int]:
    store = PostgresSignalStore.from_url(db.async_url)
    try:
        async with fake.client() as client:
            directory = StationDirectory(client, clock=lambda: now)
            providers = [
                GridpointForecastProvider(directory, ["KNYC"], "* * * * *", clock=lambda: now),
                ObservationProvider(directory, ["KNYC"], "* * * * *", clock=lambda: now),
            ]
            service = SignalsService(
                providers=providers,
                store=store,
                publisher=InMemoryPublisher(),
                mode=Mode.PAPER,
                clock=lambda: now,
            )
            await service.prime()
            return [await service.run_once(p) for p in providers]
    finally:
        await store.aclose()


def test_signals_are_stored_with_both_times_and_survive_a_restart(migrated_db: Database) -> None:
    fake = _fake()
    assert asyncio.run(_run(migrated_db, fake, T0)) == [1, 2]
    # A restarted service loads what is stored and doesn't store the same data again.
    assert asyncio.run(_run(migrated_db, fake, T0 + timedelta(minutes=10))) == [0, 0]
    # A new reading and an updated forecast are stored.
    fake.observations["KNYC"].append(observation_properties("KNYC", T0 + timedelta(minutes=51)))
    fake.gridpoints[STATIONS["KNYC"].gridpoint] = gridpoint_properties(T0 + timedelta(hours=1), T0)
    assert asyncio.run(_run(migrated_db, fake, T0 + timedelta(hours=1))) == [1, 1]

    with Session(migrated_db.engine) as session:
        rows = session.scalars(select(RawSignalRow).order_by(RawSignalRow.fetched_at)).all()
    assert [(r.name, r.subject) for r in rows].count(("observation", "KNYC")) == 3
    grid = [r for r in rows if r.name == "gridpoint_forecast"]
    assert len(grid) == 2
    assert grid[0].fetched_at == T0
    assert grid[0].valid_from == T0 and grid[0].valid_to == T0 + timedelta(hours=6)
    assert grid[0].values["layers"]["temperature"]["values"][0]["value"] == 5.0
    assert len(grid[0].values["content_hash"]) == 32


def test_recent_returns_keys_oldest_first(migrated_db: Database) -> None:
    asyncio.run(_run(migrated_db, _fake(), T0))

    async def scenario() -> None:
        store = PostgresSignalStore.from_url(migrated_db.async_url)
        try:
            keys = await store.recent("nws", T0 - timedelta(days=1))
            assert len(keys) == 3
            assert all(k.content_hash for k in keys)
            assert await store.recent("nws", T0 + timedelta(seconds=1)) == []
            assert await store.recent("other", T0 - timedelta(days=1)) == []
        finally:
            await store.aclose()

    asyncio.run(scenario())
