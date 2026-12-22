"""Scores the weather model on days it hasn't learned from.

**Walk-forward.** For each month the model is fitted only on days before it, then asked
about that month. Two tests:

* :func:`score_forecasts`: over years, against NBM taken at face value. The score is the
  ranked probability score over whole degrees: how far the curve was from what happened.
* :func:`score_against_prices`: over the days with Kalshi prices, on Kalshi's own brackets.
  Here the model runs exactly as it does live, seeing only forecasts already published.

Lower is better for both. Accuracy only: no trades, fees or fills are simulated.
"""

from __future__ import annotations

import random
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from common.domain import Market, Strike
from common.enums import MarketStatus, StrikeType
from common.events import RawSignal
from engine.fit import WINDOW_DAYS, Example, fit
from engine.history import BracketRow, ForecastRow, PriceRow
from engine.signal_view import LoadedSignals
from engine.weather_model import Curve, Parameters, WeatherModel, cover_every_value
from weather.cities import BY_STATION

__all__ = [
    "DECISION_TIMES",
    "BracketScore",
    "ForecastScore",
    "monthly_fits",
    "score_against_prices",
    "score_forecasts",
    "sure_range",
]

SETTLE_DELAY = timedelta(days=2)
"""The model of a month learns from days up to this long before it starts."""
MAX_PRICE_AGE = timedelta(hours=2)

DECISION_TIMES = {
    "day before, 11 AM Eastern": timedelta(hours=-8),
    "day before, 4 PM Eastern": timedelta(hours=-3),
    "evening before, 10 PM Eastern": timedelta(hours=3),
    "same day, 5 AM Eastern": timedelta(hours=10),
}
"""Hours from 00 UTC on the day itself. (Eastern standard time.)"""


@dataclass(frozen=True, slots=True)
class ForecastScore:
    station: str
    day: date
    lead_hours: int
    model: float
    nbm: float
    """NBM's own middle and width, uncorrected."""


@dataclass(frozen=True, slots=True)
class BracketScore:
    """Brier scores of one city and day, averaged over its brackets."""

    station: str
    day: date
    when: str
    model: float
    nbm: float
    price: float
    half: float
    """Half model, half price: what the strategy uses by default."""
    quarter: float
    """A quarter model, the rest price."""


def _month_after(day: date) -> date:
    return (day.replace(day=1) + timedelta(days=32)).replace(day=1)


def monthly_fits(
    data: Sequence[Example], first: date, last: date, *, window: int = WINDOW_DAYS
) -> Iterator[tuple[date, date, Parameters]]:
    """(month start, next month start, parameters fitted only on earlier days)."""
    ordered = sorted(data, key=lambda e: e.day)
    days = [e.day for e in ordered]
    start = first.replace(day=1)
    while start <= last:
        end = _month_after(start)
        known = ordered[
            bisect_right(days, start - SETTLE_DELAY - timedelta(days=window)) : bisect_right(
                days, start - SETTLE_DELAY
            )
        ]
        yield start, end, fit(known, f"test-{start:%Y-%m}")
        start = end


def _raw_curve(mean: float, sd: float) -> Curve:
    return Curve(float(mean), max(float(sd), 1.0))


def _ranked(curve: Curve, high: int) -> float:
    middle = round(curve.mean)
    low, top = min(middle - 25, high - 1), max(middle + 25, high + 1)
    return sum((curve.at_most(t) - (high <= t)) ** 2 for t in range(low, top + 1))


def score_forecasts(
    data: Sequence[Example], first: date, last: date, *, window: int = WINDOW_DAYS
) -> list[ForecastScore]:
    by_month: dict[date, list[Example]] = defaultdict(list)
    for e in data:
        by_month[e.day.replace(day=1)].append(e)
    scores = []
    for start, _, parameters in monthly_fits(data, first, last, window=window):
        for e in by_month[start]:
            curve = parameters.curve(e.station, e.day, e.lead_hours, e.mean, e.sd)
            scores.append(
                ForecastScore(
                    e.station,
                    e.day,
                    e.lead_hours,
                    model=_ranked(curve, e.high_f),
                    nbm=_ranked(_raw_curve(e.mean, e.sd), e.high_f),
                )
            )
    return scores


# --------------------------------------------------------------------- against prices


def _signals(forecasts: Iterable[ForecastRow]) -> list[RawSignal]:
    """The stored signals the live service would have had, dated when each was published."""
    runs: dict[tuple[str, datetime], list[ForecastRow]] = defaultdict(list)
    for f in forecasts:
        runs[f.station, f.cycle].append(f)
    return [
        RawSignal(
            signal_id=uuid5(NAMESPACE_URL, f"nbm/{station}/{cycle.isoformat()}"),
            provider="nbm",
            name="high_forecast",
            subject=station,
            fetched_at=rows[0].published_at,
            valid_from=cycle,
            values={
                "highs": [
                    {
                        "day": r.day.isoformat(),
                        "lead_hours": r.lead_hours,
                        "mean": r.mean,
                        "sd": r.sd,
                    }
                    for r in rows
                ]
            },
        )
        for (station, cycle), rows in runs.items()
    ]


def _market(b: BracketRow) -> Market:
    end = BY_STATION[b.station].day_start(b.day) + timedelta(days=1)
    return Market(
        ticker=b.ticker,
        event_ticker=b.event_ticker,
        series_ticker=b.event_ticker.partition("-")[0],
        title=b.ticker,
        status=MarketStatus.OPEN,
        close_time=end,
        strike=Strike(type=StrikeType(b.strike_type), floor=b.floor_strike, cap=b.cap_strike),
    )


def score_against_prices(
    data: Sequence[Example],
    forecasts: Sequence[ForecastRow],
    brackets: Sequence[BracketRow],
    prices: Sequence[PriceRow],
    *,
    window: int = WINDOW_DAYS,
) -> list[BracketScore]:
    """Every city, day and decision time with a full set of prices and a prediction."""
    events: dict[tuple[date, str], list[BracketRow]] = defaultdict(list)
    for b in brackets:
        events[b.day, b.station].append(b)
    quotes: dict[str, list[PriceRow]] = defaultdict(list)
    for p in prices:
        quotes[p.ticker].append(p)
    days = [d for d, _ in events]
    recent = min(days) - timedelta(days=3)
    signals = _signals(f for f in forecasts if f.day >= recent)

    scores = []
    for start, end, parameters in monthly_fits(data, min(days), max(days), window=window):
        model = WeatherModel(parameters)
        for (day, station), rows in sorted(events.items()):
            if not start <= day < end:
                continue
            markets = [_market(b) for b in rows]
            if not cover_every_value([m.strike for m in markets if m.strike]):
                continue
            for when, offset in DECISION_TIMES.items():
                now = datetime(day.year, day.month, day.day, tzinfo=UTC) + offset
                middle = [_middle(quotes[b.ticker], now) for b in rows]
                view = LoadedSignals([s for s in signals if s.subject == station], now)
                found = [model.predict(m, view, now) for m in markets]
                raw = _face_value(markets, view, day, station)
                if raw is None:
                    continue
                known = [float(p.probability.value) for p in found if p is not None]
                priced = [m for m in middle if m is not None]
                if len(known) != len(rows) or len(priced) != len(rows):
                    continue
                price = [m / sum(priced) for m in priced]
                won = [b.won for b in rows]
                scores.append(
                    BracketScore(
                        station,
                        day,
                        when,
                        model=_brier(known, won),
                        nbm=_brier(raw, won),
                        price=_brier(price, won),
                        half=_brier(_mix(known, price, 0.5), won),
                        quarter=_brier(_mix(known, price, 0.25), won),
                    )
                )
    return scores


def _face_value(
    markets: Sequence[Market], view: LoadedSignals, day: date, station: str
) -> list[float] | None:
    signal = view.latest("nbm", "high_forecast", station)
    highs = [] if signal is None else signal.values["highs"]
    for h in highs:  # type: ignore[union-attr]
        if h["day"] == day.isoformat():  # type: ignore[index, call-overload]
            curve = _raw_curve(h["mean"], h["sd"])  # type: ignore[index, call-overload, arg-type]
            return [curve.probability(m.strike) for m in markets if m.strike]
    return None


def _middle(quotes: Sequence[PriceRow], now: datetime) -> float | None:
    seen = [q for q in quotes if now - MAX_PRICE_AGE <= q.at <= now]
    if not seen:
        return None
    last = max(seen, key=lambda q: q.at)
    return float(last.yes_bid + last.yes_ask) / 2


def _mix(model: Sequence[float], price: Sequence[float], weight: float) -> list[float]:
    return [weight * m + (1 - weight) * p for m, p in zip(model, price, strict=True)]


def _brier(chances: Sequence[float], won: Sequence[bool]) -> float:
    return sum((c - w) ** 2 for c, w in zip(chances, won, strict=True)) / len(won)


def sure_range(
    scores: Sequence[BracketScore], difference: Callable[[BracketScore], float], draws: int = 2000
) -> tuple[float, float]:
    """The range that holds the true average difference with 95% confidence.

    Whole days are redrawn, because the cities of one day share its weather.
    """
    by_day: dict[date, list[float]] = defaultdict(list)
    for s in scores:
        by_day[s.day].append(difference(s))
    days = list(by_day.values())
    rng = random.Random(1)
    means = []
    for _ in range(draws):
        picked = [x for day in rng.choices(days, k=len(days)) for x in day]
        means.append(sum(picked) / len(picked))
    means.sort()
    return means[int(draws * 0.025)], means[int(draws * 0.975)]
