"""The engine service: a prediction for every open market whenever a forecast arrives.

It looks every ``poll_interval`` for forecasts it hasn't used and markets it hasn't
predicted. A prediction is saved before it is published (ADR 0007). If publishing fails
it is tried again, and after a restart every current prediction is published once more:
the same prediction twice does no harm, a lost one would.

An event is all or nothing. If its brackets leave a gap or overlap, something about it
isn't understood, and none of its markets gets a prediction.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from uuid import uuid4

from common.bus import Publisher
from common.db.models import ModelStatus
from common.domain import Market
from common.enums import MarketStatus, Source
from common.events import Envelope, Heartbeat, Prediction, new_envelope
from common.logs import correlation_context, get_logger
from engine.config import EngineSettings
from engine.metrics import Metrics
from engine.signal_view import LoadedSignals
from engine.store import EngineStore, ModelChangedError
from engine.weather_model import MAX_CYCLE_AGE, WeatherModel, cover_every_value
from weather.cities import BY_SERIES

__all__ = ["EngineService"]

log = get_logger(__name__)

RETRY_SECONDS = 5.0


def _utc_now() -> datetime:
    return datetime.now(UTC)


class EngineService:
    """Runs until :meth:`stop` is called."""

    def __init__(
        self,
        *,
        model: WeatherModel,
        store: EngineStore,
        publisher: Publisher,
        config: EngineSettings,
        metrics: Metrics | None = None,
        clock: Callable[[], datetime] = _utc_now,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.model = model
        self.metrics = metrics or Metrics()
        self._store = store
        self._publisher = publisher
        self._config = config
        self._clock = clock
        self._sleep = sleep
        self._stop = asyncio.Event()
        self._instance = socket.gethostname()
        self._started_at = clock()
        self._problem: str | None = "starting"
        self._status: ModelStatus | None = None
        self._done: dict[str, datetime] = {}
        """The newest input already used for each market."""
        self._unsent: list[Envelope[Prediction]] = []
        self._incomplete: set[str] = set()

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        """Run until stopped. A version with changed parameters stops the service."""
        tasks = [asyncio.create_task(self._predict()), asyncio.create_task(self._beat())]
        stopped = asyncio.create_task(self._stop.wait())
        try:
            done, _ = await asyncio.wait([stopped, *tasks], return_when=asyncio.FIRST_COMPLETED)
            for task in done - {stopped}:
                task.result()
        finally:
            for task in (stopped, *tasks):
                task.cancel()
            for task in (stopped, *tasks):
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    async def _predict(self) -> None:
        while True:
            try:
                if self._status is None:
                    await self.start()
                await self.step()
                self._problem = None
                await self._sleep(self._config.poll_interval)
            except ModelChangedError:
                raise  # only a new version number can fix it
            except Exception as exc:
                self._problem = f"not predicting: {type(exc).__name__}"
                self.metrics.errors.labels("loop").inc()
                log.error("engine loop failed; retrying", exc_info=True)
                await self._sleep(RETRY_SECONDS)

    async def start(self) -> None:
        """Register the model and pick up the predictions made before a restart."""
        parameters = self.model.parameters.model_dump(mode="json")
        status = await self._store.register(self.model.name, self.model.version, parameters)
        self._unsent = await self._store.current(self.model.name, self.model.version, self._clock())
        self._done = {e.payload.market_ticker: e.payload.as_of for e in self._unsent}
        self._status = status
        if status is not ModelStatus.LIVE:
            log.warning("this model version isn't live; nothing will trade on it", status=status)

    async def step(self) -> None:
        """Predict what is new, save it, then publish it."""
        now = self._clock()
        view = LoadedSignals(await self._store.signals("nbm", now - MAX_CYCLE_AGE), now)
        for city in BY_SERIES.values():
            newest = view.latest("nbm", "high_forecast", city.station)
            if newest is not None:
                self.metrics.newest_forecast.labels(city.station).set(newest.valid_from.timestamp())
        events: dict[str, list[Market]] = defaultdict(list)
        for market in await self._store.markets(tuple(BY_SERIES), now):
            events[market.event_ticker].append(market)
        self._note_incomplete({e for e, markets in events.items() if not _complete(markets)})

        for event, markets in events.items():
            if event in self._incomplete:
                continue
            correlation_id = uuid4()
            fresh = []
            for market in markets:
                if market.status is not MarketStatus.OPEN:
                    continue
                p = self.model.predict(market, view, now)
                if p is None or p.as_of <= self._done.get(
                    market.ticker, p.as_of.min.replace(tzinfo=UTC)
                ):
                    continue
                fresh.append(self._store.envelope(p, correlation_id, now))
            if not fresh:
                continue
            with correlation_context(correlation_id):
                await self._store.save(fresh)
                self._done.update((e.payload.market_ticker, e.payload.as_of) for e in fresh)
                self._unsent += fresh
                station = BY_SERIES[markets[0].series_ticker].station
                self.metrics.predictions.labels(self.model.name, station).inc(len(fresh))
                log.info("predicted", event_ticker=event, markets=len(fresh))
        await self._send(now)

    async def _send(self, now: datetime) -> None:
        while self._unsent:
            if self._unsent[0].payload.expires_at > now:
                await self._publisher.publish(self._unsent[0])
            self._unsent.pop(0)

    def _note_incomplete(self, events: set[str]) -> None:
        for event in events - self._incomplete:
            log.warning("brackets don't cover every temperature; not predicted", event_ticker=event)
        self._incomplete = events
        self.metrics.incomplete_events.set(len(events))

    # ----------------------------------------------------------------- heartbeat

    async def _beat(self) -> None:
        while True:
            try:
                await self.heartbeat()
            except Exception as exc:
                log.error("heartbeat not sent", error=repr(exc))
            await self._sleep(self._config.heartbeat_interval)

    async def heartbeat(self) -> None:
        problems = [self._problem] if self._problem else []
        if self._incomplete:
            problems.append(f"not understood: {', '.join(sorted(self._incomplete))}")
        if self._status not in (None, ModelStatus.LIVE):
            problems.append(f"model version is {self._status}")
        beat = Heartbeat(
            service=Source.ENGINE,
            instance=self._instance,
            started_at=self._started_at,
            status="degraded" if problems else "ok",
            detail="; ".join(problems) or "predicting",
        )
        await self._publisher.publish(
            new_envelope(beat, source=Source.ENGINE, mode=self._store.mode, ts=self._clock())
        )


def _complete(markets: list[Market]) -> bool:
    strikes = [m.strike for m in markets if m.strike is not None]
    return len(strikes) == len(markets) and cover_every_value(strikes)
