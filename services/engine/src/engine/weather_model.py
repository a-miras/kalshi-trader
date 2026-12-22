"""Weather model v1: a probability for every daily-high bracket.

For one city and day it takes NBM's forecast high and makes one bell curve of possible
highs:

* the **middle** is NBM's expected high plus the city's usual error in that season;
* the **width** comes from how far off NBM has been at that many hours ahead when it was
  equally (un)sure of itself, times how hard that city is to forecast.

Every bracket of a day is read off the same curve, so their probabilities add up to
exactly 1. The curve's numbers are :class:`Parameters`, fitted by :mod:`engine.fit`.

Pure: no I/O and no clock. The same code runs live and in tests on past days.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from importlib import resources
from itertools import pairwise
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, PositiveFloat

from common.domain import Market, SignalView, Strike
from common.enums import StrikeType
from common.events import Prediction
from common.money import Probability
from weather.cities import BY_SERIES, City, event_day

__all__ = [
    "SEASONS",
    "CityParameters",
    "Curve",
    "Parameters",
    "Spread",
    "WeatherModel",
    "cover_every_value",
    "season",
]

SEASONS = ("winter", "spring", "summer", "autumn")
MAX_CYCLE_AGE = timedelta(hours=9)
"""A forecast is replaced every 6 hours and takes over an hour to arrive. Past this one
has been missed, and the old one no longer counts."""
CUTOFF = timedelta(hours=7)
"""No predictions after 7 AM local standard time on the day itself: traders then watch
the temperature climb, which this model doesn't."""


def season(day: date) -> str:
    return SEASONS[day.month % 12 // 3]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class CityParameters(_Frozen):
    bias: dict[str, float]
    """Degrees to add to NBM's expected high, by season."""
    scale: PositiveFloat
    """This city's errors against the average city's."""


class Spread(_Frozen):
    """Expected squared error: ``base + slope * (NBM's standard deviation) ** 2``."""

    base: PositiveFloat
    slope: float


class Parameters(_Frozen):
    """Everything the model learned."""

    version: str
    trained_from: date
    trained_through: date
    cities: dict[str, CityParameters]
    """By station."""
    spread: dict[int, Spread]
    """By hours ahead."""

    @classmethod
    def load(cls) -> Parameters:
        """The parameters shipped with this version of the code."""
        file = resources.files("engine") / "weather_v1.json"
        return cls.model_validate_json(file.read_text(encoding="utf-8"))

    def curve(self, station: str, day: date, lead_hours: int, mean: float, sd: float) -> Curve:
        """The curve of possible highs. KeyError for an unknown station or lead."""
        city, spread = self.cities[station], self.spread[lead_hours]
        variance = spread.base + spread.slope * sd * sd
        return Curve(mean + city.bias[season(day)], city.scale * math.sqrt(variance))


@dataclass(frozen=True, slots=True)
class Curve:
    """A normal distribution of the high, which is always a whole degree."""

    mean: float
    sd: float

    def at_most(self, degrees: int) -> float:
        """The probability of a high of ``degrees`` or lower."""
        return 0.5 * (1 + math.erf((degrees + 0.5 - self.mean) / (self.sd * math.sqrt(2))))

    def probability(self, strike: Strike) -> float:
        """The probability that ``strike`` resolves YES, exact to 4 decimals.

        The curve is rounded, not the difference. Neighbouring brackets then share the
        same rounded number, and a full set of brackets adds up to exactly 1.
        """
        low, high = _whole_degrees(strike)
        below = 0 if low is None else round(self.at_most(low - 1) * 10_000)
        up_to = 10_000 if high is None else round(self.at_most(high) * 10_000)
        return (up_to - below) / 10_000


def _whole_degrees(strike: Strike) -> tuple[int | None, int | None]:
    """The lowest and highest whole degree that resolve YES (None: no limit)."""
    low = high = None
    if strike.floor is not None:
        above = strike.type is StrikeType.GREATER
        low = math.floor(strike.floor) + 1 if above else math.ceil(strike.floor)
    if strike.cap is not None:
        under = strike.type is StrikeType.LESS
        high = math.ceil(strike.cap) - 1 if under else math.floor(strike.cap)
    return low, high


def cover_every_value(strikes: Sequence[Strike]) -> bool:
    """Whether exactly one of ``strikes`` resolves YES for every possible high."""
    ranges = sorted(
        (_whole_degrees(s) for s in strikes),
        key=lambda r: -math.inf if r[0] is None else r[0],
    )
    if not ranges or ranges[0][0] is not None or ranges[-1][1] is not None:
        return False
    return all(high is not None and low == high + 1 for (_, high), (low, _) in pairwise(ranges))


class WeatherModel:
    """Implements :class:`common.protocols.Model`."""

    name = "weather_high"

    def __init__(self, parameters: Parameters) -> None:
        self.parameters = parameters
        self.version = parameters.version

    def predict(self, market: Market, signals: SignalView, now: datetime) -> Prediction | None:
        """None if the market isn't a daily high, it is too late in the day, or there is
        no recent forecast."""
        city = BY_SERIES.get(market.series_ticker)
        day = event_day(market.event_ticker)
        if city is None or day is None or market.strike is None:
            return None
        signal = signals.latest("nbm", "high_forecast", city.station)
        if signal is None:
            return None
        expires = min(
            signal.valid_from + MAX_CYCLE_AGE, city.day_start(day) + CUTOFF, market.close_time
        )
        if now >= expires or signal.fetched_at >= expires:
            return None
        curve = self._curve(city, day, signal.values)
        if curve is None:
            return None
        return Prediction(
            prediction_id=_new_id(),
            market_ticker=market.ticker,
            model=self.name,
            model_version=self.version,
            probability=Probability.from_float(curve.probability(market.strike)),
            as_of=signal.fetched_at,
            expires_at=expires,
        )

    def _curve(self, city: City, day: date, values: dict[str, Any]) -> Curve | None:
        for high in values["highs"]:
            if high["day"] == day.isoformat():
                lead = high["lead_hours"]
                if lead not in self.parameters.spread or city.station not in self.parameters.cities:
                    return None
                return self.parameters.curve(city.station, day, lead, high["mean"], high["sd"])
        return None


def _new_id() -> UUID:
    return uuid4()
