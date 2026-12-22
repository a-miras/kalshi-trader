"""Learning from past errors, and scoring only on days not learned from."""

import random
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from engine import evaluate
from engine.evaluate import monthly_fits, score_against_prices, score_forecasts, sure_range
from engine.fit import Example, examples, fit
from engine.history import BracketRow, ForecastRow, HighRow, PriceRow, _write, read_rows
from engine.report import forecast_table, price_table

FIRST = date(2025, 1, 1)


def past(days: int = 800, *, bias: float = 2.0) -> list[Example]:
    """A forecast that runs too low, in a city twice as hard to forecast as the other."""
    rng = random.Random(7)
    return [
        Example(
            station,
            FIRST + timedelta(days=i),
            lead,
            mean=60,
            sd=2,
            high_f=round(rng.gauss(60 + bias, wide)),
        )
        for i in range(days)
        for station, wide in (("KNYC", 2.0), ("KDEN", 4.0))
        for lead in (17, 29)
    ]


def test_it_learns_the_bias_and_how_hard_each_city_is() -> None:
    parameters = fit(past(), "t")
    for city in parameters.cities.values():
        assert all(1.0 < b < 2.5 for b in city.bias.values())
    easy = parameters.curve("KNYC", FIRST, 17, 60, 2)
    hard = parameters.curve("KDEN", FIRST, 17, 60, 2)
    assert easy.sd == pytest.approx(2.0, rel=0.15)
    assert hard.sd == pytest.approx(4.0, rel=0.15)


def test_few_days_are_not_trusted() -> None:
    bias = fit(past(20), "t").cities["KNYC"].bias
    assert 0 < bias["winter"] < 1.0  # the true 2.0, pulled hard towards zero


def test_nothing_to_learn_from() -> None:
    with pytest.raises(ValueError, match="nothing to learn"):
        fit([], "t")


def test_kalshis_number_wins_over_the_climate_record() -> None:
    row = _forecast(FIRST, 60)
    ghcn, kalshi = (HighRow("KNYC", FIRST, h, s) for h, s in ((60, "ghcn"), (61, "kalshi")))
    for highs in ([ghcn, kalshi], [kalshi, ghcn]):
        assert [e.high_f for e in examples([row], highs)] == [61]
    assert examples([row], []) == []


def test_each_month_is_fitted_only_on_earlier_days() -> None:
    fits = list(monthly_fits(past(), date(2026, 3, 15), date(2026, 5, 2), window=100))
    assert [f[0] for f in fits] == [date(2026, 3, 1), date(2026, 4, 1), date(2026, 5, 1)]
    for start, _, parameters in fits:
        assert parameters.trained_through == start - timedelta(days=2)
        assert parameters.trained_from == start - timedelta(days=101)


def test_correcting_a_biased_forecast_scores_better() -> None:
    scores = score_forecasts(past(), date(2026, 1, 1), date(2026, 2, 28))
    assert {s.day for s in scores} == {date(2026, 1, 1) + timedelta(days=i) for i in range(59)}
    assert sum(s.model for s in scores) < 0.9 * sum(s.nbm for s in scores)
    assert "| New York |" in forecast_table(
        [*scores] + [evaluate.ForecastScore(c, FIRST, 17, 1, 1) for c in _OTHERS]
    )


_OTHERS = ("KMDW", "KMIA", "KAUS", "KLAX", "KPHL")


# --------------------------------------------------------------------- against prices


def _forecast(day: date, mean: int, *, hours_late: int = 1) -> ForecastRow:
    """The 19 UTC run of the day before."""
    cycle = datetime(day.year, day.month, day.day, 19, tzinfo=UTC) - timedelta(days=1)
    return ForecastRow(
        station="KNYC",
        cycle=cycle,
        day=day,
        lead_hours=29,
        published_at=cycle + timedelta(hours=hours_late),
        version="",
        mean=mean,
        sd=2,
        p10=0,
        p25=0,
        p50=0,
        p75=0,
        p90=0,
    )


DAY = date(2026, 6, 10)
EVENT = "KXHIGHNY-26JUN10"


def _brackets() -> list[BracketRow]:
    return [
        BracketRow(f"{EVENT}-{i}", EVENT, "KNYC", DAY, kind, floor, cap, won)
        for i, (kind, floor, cap, won) in enumerate(
            [
                ("less", None, Decimal(60), False),
                ("between", Decimal(60), Decimal(63), True),
                ("greater", Decimal(63), None, False),
            ]
        )
    ]


def _prices(middle: str = "0.80") -> list[PriceRow]:
    at = datetime(2026, 6, 10, 3, tzinfo=UTC)
    side = (1 - Decimal(middle)) / 2
    cent = Decimal("0.01")
    return [
        PriceRow(f"{EVENT}-{i}", at, p - cent, p + cent)
        for i, p in enumerate((side, Decimal(middle), side))
    ]


def test_brackets_are_scored_like_the_price() -> None:
    scores = score_against_prices(past(500), [_forecast(DAY, 60)], _brackets(), _prices())
    assert [s.when for s in scores] == ["evening before, 10 PM Eastern"]
    (s,) = scores
    assert s.price == pytest.approx((0.1**2 + 0.2**2 + 0.1**2) / 3)
    assert 0 < s.model < 1
    assert min(s.price, s.model) <= s.half <= max(s.price, s.model)
    low, high = sure_range(scores, lambda x: x.model - x.price, draws=50)
    assert low == high == pytest.approx(s.model - s.price)


def test_a_forecast_not_published_yet_is_never_used() -> None:
    late = _forecast(DAY, 60, hours_late=9)  # 04 UTC, after the decision at 03 UTC
    assert score_against_prices(past(500), [late], _brackets(), _prices()) == []


def test_incomplete_days_are_left_out() -> None:
    f = [_forecast(DAY, 60)]
    assert score_against_prices(past(500), f, _brackets(), _prices()[:2]) == []
    assert score_against_prices(past(500), f, _brackets()[:2], _prices()) == []


def test_price_table_lists_each_time() -> None:
    scores = [
        evaluate.BracketScore(c, DAY, when, 0.2, 0.3, 0.1, 0.15, 0.12)
        for when in evaluate.DECISION_TIMES
        for c in ("KNYC", "KDEN", *_OTHERS)
    ]
    table = price_table(scores)
    assert "| day before, 11 AM Eastern | 7 | 0.1000 | 0.2000 | 0.3000 | 0.1500 | 0.1200 |" in table
    assert "+0.1000 to +0.1000" in table


# --------------------------------------------------------------------- files


def test_rows_survive_a_file(tmp_path: Path) -> None:
    path = tmp_path / "x" / "brackets.csv"
    rows = _brackets()
    _write(path, rows[:1], BracketRow)
    _write(path, rows[1:], BracketRow, append=True)
    assert read_rows(path, BracketRow) == rows
    _write(tmp_path / "f.csv", [_forecast(DAY, 60)], ForecastRow)
    assert read_rows(tmp_path / "f.csv", ForecastRow) == [_forecast(DAY, 60)]
    assert read_rows(tmp_path / "none.csv", HighRow) == []
