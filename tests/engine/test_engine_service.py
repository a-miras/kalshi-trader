"""The engine service against a real database: what it saves, publishes and refuses."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from common.bus import InMemoryPublisher
from common.db.models import (
    Base,
    EventRow,
    MarketRow,
    ModelStatus,
    ModelVersionRow,
    PredictionRow,
    RawSignalRow,
    SeriesRow,
)
from common.enums import MarketStatus, Mode
from common.events import Envelope, Heartbeat
from engine.config import EngineSettings
from engine.service import EngineService
from engine.store import EngineStore, ModelChangedError
from engine.weather_model import Parameters, WeatherModel
from strategy.store import StrategyStore
from tests.db.conftest import Database

CYCLE = datetime(2026, 12, 22, 19, tzinfo=UTC)
EVENT = "KXHIGHNY-26DEC23"
STRIKES: dict[str, dict[str, Any]] = {
    "T58": {"strike_type": "less", "floor_strike": None, "cap_strike": 58},
    "B59": {"strike_type": "between", "floor_strike": 58, "cap_strike": 60},
    "B62": {"strike_type": "between", "floor_strike": 61, "cap_strike": 63},
    "T63": {"strike_type": "greater", "floor_strike": 63, "cap_strike": None},
}


class FlakyPublisher(InMemoryPublisher):
    down = False

    async def publish(self, envelope: Envelope[Any]) -> None:
        if self.down:
            raise ConnectionError("redis is down")
        await super().publish(envelope)


@dataclass
class World:
    db: Database
    now: datetime = CYCLE + timedelta(minutes=80)
    parameters: Parameters = field(default_factory=Parameters.load)
    publisher: FlakyPublisher = field(default_factory=FlakyPublisher)

    def add(self, *rows: Base) -> None:
        with Session(self.db.engine) as session:
            session.add_all(rows)
            session.commit()

    def sql(self, statement: str) -> None:
        with self.db.engine.begin() as conn:
            conn.execute(text(statement))

    def seed(self) -> None:
        self.add(SeriesRow(ticker="KXHIGHNY", title="s", fetched_at=self.now))
        self.add(
            EventRow(
                event_ticker=EVENT,
                series_ticker="KXHIGHNY",
                title="e",
                mutually_exclusive=True,
                fetched_at=self.now,
            )
        )
        self.add(*(self.market(name, raw) for name, raw in STRIKES.items()))

    def market(self, name: str, raw: dict[str, Any]) -> MarketRow:
        return MarketRow(
            ticker=f"{EVENT}-{name}",
            event_ticker=EVENT,
            series_ticker="KXHIGHNY",
            title=name,
            status=MarketStatus.OPEN,
            close_time=datetime(2026, 12, 24, 4, 59, tzinfo=UTC),
            raw=raw,
            fetched_at=self.now,
        )

    def forecast(self, cycle: datetime, lead: int, mean: int) -> None:
        high = {"day": "2026-12-23", "lead_hours": lead, "mean": mean, "sd": 2}
        self.add(
            RawSignalRow(
                signal_id=uuid.uuid4(),
                provider="nbm",
                name="high_forecast",
                subject="KNYC",
                fetched_at=cycle + timedelta(minutes=75),
                valid_from=cycle,
                values={"highs": [high]},
            )
        )

    def rows(self) -> list[PredictionRow]:
        with Session(self.db.engine) as session:
            return list(session.scalars(select(PredictionRow).order_by(PredictionRow.as_of)))

    def run(self, scenario: Callable[[EngineService], Awaitable[None]]) -> None:
        async def main() -> None:
            store = EngineStore.from_url(self.db.async_url, Mode.PAPER)
            try:
                await scenario(
                    EngineService(
                        model=WeatherModel(self.parameters),
                        store=store,
                        publisher=self.publisher,
                        config=EngineSettings(),
                        clock=lambda: self.now,
                    )
                )
            finally:
                await store.aclose()

        asyncio.run(main())


@pytest.fixture
def world(migrated_db: Database) -> World:
    w = World(migrated_db)
    w.seed()
    return w


async def _start_and_step(service: EngineService) -> None:
    await service.start()
    await service.step()


def test_every_bracket_gets_one_saved_and_published_prediction(world: World) -> None:
    world.forecast(CYCLE, 29, 61)

    async def scenario(service: EngineService) -> None:
        await _start_and_step(service)
        await service.step()  # nothing new

    world.run(scenario)
    rows = world.rows()
    assert {r.market_ticker for r in rows} == {f"{EVENT}-{n}" for n in STRIKES}
    assert sum((r.probability.value for r in rows), Decimal(0)) == 1
    assert {r.expires_at for r in rows} == {CYCLE + timedelta(hours=9)}
    assert len({r.correlation_id for r in rows}) == 1
    published = world.publisher.of_type("prediction")
    assert {e.payload.prediction_id for e in published} == {r.prediction_id for r in rows}
    assert len(published) == 4


def test_a_newer_forecast_replaces_the_predictions(world: World) -> None:
    world.forecast(CYCLE, 29, 61)

    async def scenario(service: EngineService) -> None:
        await _start_and_step(service)
        world.forecast(CYCLE + timedelta(hours=6), 23, 66)
        world.now += timedelta(hours=6)
        await service.step()

    world.run(scenario)
    top = [float(r.probability.value) for r in world.rows() if r.market_ticker.endswith("T63")]
    assert len(world.rows()) == 8
    assert top[0] < top[1]


def test_a_market_that_opens_later_is_predicted_too(world: World) -> None:
    world.forecast(CYCLE, 29, 61)
    world.sql("UPDATE markets SET status = 'unopened' WHERE ticker LIKE '%B62'")

    async def scenario(service: EngineService) -> None:
        await _start_and_step(service)
        assert len(world.rows()) == 3
        world.sql("UPDATE markets SET status = 'open'")
        await service.step()

    world.run(scenario)
    assert len(world.rows()) == 4


@pytest.mark.parametrize(
    "change",
    [
        "DELETE FROM markets WHERE ticker LIKE '%B62'",
        """UPDATE markets SET raw = '{"strike_type": "custom"}' WHERE ticker LIKE '%B62'""",
    ],
)
def test_an_event_that_is_not_understood_is_left_alone(world: World, change: str) -> None:
    world.forecast(CYCLE, 29, 61)
    world.sql(change)

    async def scenario(service: EngineService) -> None:
        await _start_and_step(service)
        await service.heartbeat()

    world.run(scenario)
    assert world.rows() == []
    (beat,) = world.publisher.of_type("heartbeat")
    assert isinstance(beat.payload, Heartbeat)
    assert beat.payload.status == "degraded"
    assert EVENT in (beat.payload.detail or "")


def test_predictions_survive_a_bus_outage_and_a_restart(world: World) -> None:
    world.forecast(CYCLE, 29, 61)

    async def outage(service: EngineService) -> None:
        await service.start()
        world.publisher.down = True
        with pytest.raises(ConnectionError):
            await service.step()
        world.publisher.down = False
        await service.step()

    world.run(outage)
    first = [e.payload.prediction_id for e in world.publisher.of_type("prediction")]
    assert len(first) == 4

    world.publisher.published.clear()
    world.run(_start_and_step)
    again = [e.payload.prediction_id for e in world.publisher.of_type("prediction")]
    assert sorted(map(str, again)) == sorted(map(str, first))
    assert len(world.rows()) == 4


def test_the_version_is_registered_once_and_can_be_retired(world: World) -> None:
    world.run(lambda s: s.start())
    with Session(world.db.engine) as session:
        (row,) = session.scalars(select(ModelVersionRow))
        assert (row.model, row.version, row.status) == ("weather_high", "1.0.0", ModelStatus.LIVE)
        assert row.params["trained_through"] == "2026-12-21"

    world.sql("UPDATE model_versions SET status = 'retired'")

    async def scenario(service: EngineService) -> None:
        await service.start()
        await service.heartbeat()

    world.run(scenario)
    beat = world.publisher.of_type("heartbeat")[-1].payload
    assert beat.status == "degraded" and "retired" in beat.detail


def test_changed_parameters_need_a_new_version(world: World) -> None:
    world.run(lambda s: s.start())
    world.parameters = world.parameters.model_copy(
        update={"trained_through": world.parameters.trained_from}
    )

    async def scenario(service: EngineService) -> None:
        with pytest.raises(ModelChangedError):
            await service.run()

    world.run(scenario)


def test_the_strategy_accepts_what_the_engine_publishes(world: World) -> None:
    world.forecast(CYCLE, 29, 61)
    world.run(_start_and_step)

    async def accept() -> list[bool]:
        store = StrategyStore.from_url(world.db.async_url, Mode.PAPER)
        try:
            assert len(await store.latest_predictions(world.now)) == 4
            return [await store.accept(e) for e in world.publisher.of_type("prediction")]
        finally:
            await store.aclose()

    assert asyncio.run(accept()) == [True] * 4
