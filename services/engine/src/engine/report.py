"""The evaluation as Markdown tables."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from statistics import fmean

from engine.evaluate import DECISION_TIMES, BracketScore, ForecastScore, sure_range
from weather.cities import CITIES

__all__ = ["forecast_table", "price_table"]


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    lines = [header, ["---"] * len(header), *rows]
    return "\n".join("| " + " | ".join(line) + " |" for line in lines)


def forecast_table(scores: Sequence[ForecastScore]) -> str:
    """The model against plain NBM, by hours ahead and by city."""

    def row(name: str, group: Sequence[ForecastScore]) -> list[str]:
        model, nbm = fmean(s.model for s in group), fmean(s.nbm for s in group)
        return [name, str(len(group)), f"{model:.3f}", f"{nbm:.3f}", f"{model / nbm - 1:+.1%}"]

    leads = sorted({s.lead_hours for s in scores})
    rows = [row("All", scores)]
    rows += [row(f"{n} hours ahead", [s for s in scores if s.lead_hours == n]) for n in leads]
    rows += [row(c.name, [s for s in scores if s.station == c.station]) for c in CITIES]
    return _table(["", "Forecasts", "Model", "Plain NBM", "Difference"], rows)


def price_table(scores: Sequence[BracketScore]) -> str:
    """The model, plain NBM and mixes against Kalshi's price: Brier scores."""
    columns: tuple[tuple[str, Callable[[BracketScore], float]], ...] = (
        ("Kalshi's price", lambda s: s.price),
        ("Model", lambda s: s.model),
        ("Plain NBM", lambda s: s.nbm),
        ("Half model, half price", lambda s: s.half),
        ("Quarter model", lambda s: s.quarter),
    )

    def row(name: str, group: Sequence[BracketScore]) -> list[str]:
        return [name, str(len(group)), *(f"{fmean(c(s) for s in group):.4f}" for _, c in columns)]

    by_time = {w: [s for s in scores if s.when == w] for w in DECISION_TIMES}
    main = _table(
        ["", "City-days", *(name for name, _ in columns)],
        [row(w, g) for w, g in by_time.items()]
        + [row(c.name, [s for s in scores if s.station == c.station]) for c in CITIES],
    )
    ranges = _table(
        ["Worse than the price by", *(name for name, _ in columns[1:])],
        [
            [w, *(_range(group, column) for _, column in columns[1:])]
            for w, group in by_time.items()
        ],
    )
    return f"{main}\n\n95% ranges (above zero: the price was better):\n\n{ranges}"


def _range(group: Sequence[BracketScore], column: Callable[[BracketScore], float]) -> str:
    low, high = sure_range(group, lambda s: column(s) - s.price)
    return f"{low:+.4f} to {high:+.4f}"
