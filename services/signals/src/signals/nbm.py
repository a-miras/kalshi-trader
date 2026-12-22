"""Two more weather providers: NBM forecasts and final daily highs.

Stored signals (``raw_signals``, ``subject`` = station id):

* ``provider = "nbm"``, ``name = "high_forecast"``: one row per station and NBM run, with
  the forecast high of each day ahead, its uncertainty and five percentiles.
  ``valid_from`` is the run's time. The weather model (WP1.3) predicts from it.
* ``provider = "kalshi"``, ``name = "final_high"``: one row per station and day, with the
  number Kalshi settled on. ``valid_from``/``valid_to`` are the weather day.

NBM runs at 01, 07, 13 and 19 UTC reach the archive a little over an hour later. Until
then a run simply isn't there, which is only an error once it is :data:`OVERDUE`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import uuid4

from common.events import RawSignal
from common.logs import get_logger
from kalshi_client.errors import KalshiError
from kalshi_client.models import MarketsPage
from weather.cities import BY_STATION, City
from weather.highs import final_highs
from weather.nbm import NbmArchive, NbmError, NbmNotFound, latest_cycle

__all__ = ["FinalHighProvider", "NbmForecastProvider"]

log = get_logger(__name__)

EARLIEST = timedelta(minutes=55)
"""No run has been published sooner than this after its start."""
OVERDUE = timedelta(hours=3)
MARKETS = 60
"""How many settled markets to read per city: about ten days of brackets."""

Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class NbmForecastProvider:
    """The newest NBM forecast of the daily high for every station."""

    name: str = "nbm"
    product: str = "high_forecast"
    keep_alive: timedelta | None = None

    def __init__(
        self,
        archive: NbmArchive,
        stations: Sequence[str],
        schedule: str,
        *,
        clock: Clock = _utc_now,
    ) -> None:
        self.archive = archive
        self.stations = tuple(stations)
        self.schedule = schedule
        self.errors: dict[str, str] = {}
        self._clock = clock
        self._newest: dict[str, datetime] = {}

    @property
    def job(self) -> str:
        return f"{self.name}.{self.product}"

    def saved(self, stored: Iterable[tuple[str, str, datetime]]) -> None:
        for name, station, cycle in stored:
            if name == self.product:
                self._newest[station] = max(cycle, self._newest.get(station, cycle))

    async def fetch(self, now: datetime) -> list[RawSignal]:
        self.errors = {}
        cycle = latest_cycle(now - EARLIEST)
        signals = []
        for station in self.stations:
            newest = self._newest.get(station)
            if newest is not None and newest >= cycle:
                continue
            try:
                report = await self.archive.fetch(cycle, station)
            except NbmNotFound as exc:
                if now - cycle >= OVERDUE:
                    self._failed(station, exc)
                continue
            except NbmError as exc:
                self._failed(station, exc)
                continue
            signals.append(
                RawSignal(
                    signal_id=uuid4(),
                    provider=self.name,
                    name=self.product,
                    subject=station,
                    fetched_at=self._clock(),
                    valid_from=report.cycle,
                    valid_to=None,
                    values={
                        "published_at": report.published_at.isoformat(),
                        "version": report.version,
                        "highs": [
                            {**asdict(high), "day": high.day.isoformat()} for high in report.highs
                        ],
                    },
                )
            )
        return signals

    def _failed(self, station: str, exc: Exception) -> None:
        self.errors[station] = f"{type(exc).__name__}: {exc}"
        log.warning("nbm fetch failed", station=station, error=self.errors[station])


class SettledMarkets(Protocol):
    """The part of :class:`kalshi_client.rest.KalshiRestClient` used here."""

    async def get_markets(
        self, *, status: str | None = ..., series_ticker: str | None = ..., limit: int = ...
    ) -> MarketsPage: ...


class FinalHighProvider:
    """The final highs of recently settled days, from Kalshi's public market data."""

    name: str = "kalshi"
    product: str = "final_high"
    keep_alive: timedelta | None = None

    def __init__(
        self,
        kalshi: SettledMarkets,
        stations: Sequence[str],
        schedule: str,
        *,
        clock: Clock = _utc_now,
    ) -> None:
        self.kalshi = kalshi
        self.cities: tuple[City, ...] = tuple(BY_STATION[s] for s in stations if s in BY_STATION)
        self.schedule = schedule
        self.errors: dict[str, str] = {}
        self._clock = clock

    @property
    def job(self) -> str:
        return f"{self.name}.{self.product}"

    def saved(self, stored: Iterable[tuple[str, str, datetime]]) -> None:
        return None

    async def fetch(self, now: datetime) -> list[RawSignal]:
        self.errors = {}
        signals = []
        for city in self.cities:
            try:
                page = await self.kalshi.get_markets(
                    series_ticker=city.series, status="settled", limit=MARKETS
                )
            except KalshiError as exc:
                self.errors[city.station] = f"{type(exc).__name__}: {exc}"
                log.warning("final highs not read", station=city.station, error=str(exc))
                continue
            for final in final_highs(page.markets):
                start = city.day_start(final.day)
                signals.append(
                    RawSignal(
                        signal_id=uuid4(),
                        provider=self.name,
                        name=self.product,
                        subject=city.station,
                        fetched_at=self._clock(),
                        valid_from=start,
                        valid_to=start + timedelta(days=1),
                        values={
                            "day": final.day.isoformat(),
                            "high_f": final.high_f,
                            "event_ticker": final.event_ticker,
                        },
                    )
                )
        return signals
