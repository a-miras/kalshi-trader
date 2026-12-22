"""Fits the weather model's numbers to past NBM errors.

1. **Bias.** The average error of each city in each season. With few days it is pulled
   towards the city's yearly average, and that towards zero, as if :data:`SHRINK` more
   errors of that average had been seen.
2. **Spread.** At each number of hours ahead, a straight line from NBM's own variance to
   the squared error that was left.
3. **Scale.** How much larger or smaller each city's errors are than that line says.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date

from engine.history import ForecastRow, HighRow
from engine.weather_model import SEASONS, CityParameters, Parameters, Spread, season

__all__ = ["SHRINK", "WINDOW_DAYS", "Example", "examples", "fit"]

WINDOW_DAYS = 365
"""How far back to learn from. NBM changes: its highs were a degree too low in 2022 and
aren't now. Of 1, 2 and 4 years, one year did best on 2024 and 2025."""
SHRINK = 200
"""Also chosen on 2024 and 2025, from 20 to 200. It makes little difference."""
MIN_VARIANCE = 0.3


@dataclass(frozen=True, slots=True)
class Example:
    """One past forecast and what really happened."""

    station: str
    day: date
    lead_hours: int
    mean: int
    sd: int
    high_f: int


def examples(forecasts: Iterable[ForecastRow], highs: Iterable[HighRow]) -> list[Example]:
    """Match forecasts with final highs. Kalshi's number wins where both sources exist."""
    final: dict[tuple[str, date], HighRow] = {}
    for h in highs:
        if (h.station, h.day) not in final or h.source == "kalshi":
            final[h.station, h.day] = h
    return [
        Example(f.station, f.day, f.lead_hours, f.mean, f.sd, final[f.station, f.day].high_f)
        for f in forecasts
        if (f.station, f.day) in final
    ]


def fit(data: Sequence[Example], version: str) -> Parameters:
    """Learn the parameters from ``data``. Every station and lead must have examples."""
    if not data:
        raise ValueError("nothing to learn from")
    errors: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    for e in data:
        errors[e.station][season(e.day)].append(e.high_f - e.mean)
    bias = {}
    for station, seasons in errors.items():
        overall = _pulled([x for xs in seasons.values() for x in xs], 0.0)
        bias[station] = {s: _pulled(seasons.get(s, []), overall) for s in SEASONS}

    points: dict[int, list[tuple[float, float]]] = defaultdict(list)
    for e in data:
        left = e.high_f - e.mean - bias[e.station][season(e.day)]
        points[e.lead_hours].append((float(e.sd * e.sd), left * left))
    spread = {lead: _line(xy) for lead, xy in sorted(points.items())}

    ratios: dict[str, list[float]] = defaultdict(list)
    for e in data:
        left = e.high_f - e.mean - bias[e.station][season(e.day)]
        line = spread[e.lead_hours]
        ratios[e.station].append(left * left / (line.base + line.slope * e.sd * e.sd))
    return Parameters(
        version=version,
        trained_from=min(e.day for e in data),
        trained_through=max(e.day for e in data),
        cities={
            station: CityParameters(
                bias={s: round(b, 3) for s, b in bias[station].items()},
                scale=round(math.sqrt(sum(r) / len(r)), 4),
            )
            for station, r in sorted(ratios.items())
        },
        spread={
            lead: Spread(base=round(s.base, 4), slope=round(s.slope, 4))
            for lead, s in spread.items()
        },
    )


def _pulled(values: Sequence[float], towards: float) -> float:
    return (sum(values) + SHRINK * towards) / (len(values) + SHRINK)


def _line(points: Sequence[tuple[float, float]]) -> Spread:
    """Least squares, with a positive base and a slope that never goes down."""
    n = len(points)
    mean_x = sum(x for x, _ in points) / n
    mean_y = sum(y for _, y in points) / n
    var_x = sum((x - mean_x) ** 2 for x, _ in points)
    slope = 0.0
    if var_x > 0:
        slope = max(sum((x - mean_x) * (y - mean_y) for x, y in points) / var_x, 0.0)
    base = mean_y - slope * mean_x
    return Spread(base=max(base, MIN_VARIANCE), slope=slope)
