"""The weather model: brackets of one curve, and when it stays silent."""

import random
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st

from common.domain import Market, Strike
from common.enums import MarketStatus, StrikeType
from common.events import RawSignal
from common.protocols import Model
from engine.signal_view import LoadedSignals
from engine.weather_model import (
    CityParameters,
    Curve,
    Parameters,
    Spread,
    WeatherModel,
    cover_every_value,
    season,
)
from weather.cities import CITIES

DAY = date(2026, 12, 23)
CYCLE = datetime(2026, 12, 22, 19, tzinfo=UTC)
FETCHED = CYCLE + timedelta(minutes=75)
NOW = FETCHED + timedelta(minutes=5)


def greater(floor: float) -> Strike:
    return Strike(type=StrikeType.GREATER, floor=Decimal(str(floor)))


def less(cap: float) -> Strike:
    return Strike(type=StrikeType.LESS, cap=Decimal(str(cap)))


def between(floor: float, cap: float) -> Strike:
    return Strike(type=StrikeType.BETWEEN, floor=Decimal(str(floor)), cap=Decimal(str(cap)))


def brackets(bottom: int, count: int = 4) -> list[Strike]:
    """Kalshi's usual set: under ``bottom``, ``count`` pairs of degrees, and above."""
    pairs = [between(bottom + 2 * i, bottom + 2 * i + 1) for i in range(count)]
    return [less(bottom), *pairs, greater(bottom + 2 * count - 1)]


PARAMETERS = Parameters(
    version="t",
    trained_from=date(2025, 1, 1),
    trained_through=date(2025, 12, 31),
    cities={
        "KNYC": CityParameters(
            bias={"winter": 1.0, "spring": 0.0, "summer": -1.0, "autumn": 0.0}, scale=2.0
        )
    },
    spread={29: Spread(base=1.0, slope=2.0)},
)
MODEL = WeatherModel(PARAMETERS)


def market(strike: Strike | None = None, **changes: Any) -> Market:
    values: dict[str, Any] = {
        "ticker": "KXHIGHNY-26DEC23-B62.5",
        "event_ticker": "KXHIGHNY-26DEC23",
        "series_ticker": "KXHIGHNY",
        "title": "High in NYC",
        "status": MarketStatus.OPEN,
        "close_time": datetime(2026, 12, 24, 4, 59, tzinfo=UTC),
        "strike": strike or between(62, 63),
    }
    return Market(**(values | changes))


def signal(cycle: datetime = CYCLE, fetched: datetime | None = None, **high: Any) -> RawSignal:
    values: dict[str, Any] = {"day": DAY.isoformat(), "lead_hours": 29, "mean": 61, "sd": 2}
    return RawSignal(
        signal_id=uuid4(),
        provider="nbm",
        name="high_forecast",
        subject="KNYC",
        fetched_at=fetched or cycle + timedelta(minutes=75),
        valid_from=cycle,
        values={"highs": [values | high]},
    )


def view(signals: Sequence[RawSignal], now: datetime = NOW) -> LoadedSignals:
    return LoadedSignals(signals, now)


# --------------------------------------------------------------------- brackets


@given(
    mean=st.floats(-20, 120),
    sd=st.floats(0.5, 15),
    bottom=st.integers(-20, 110),
    count=st.integers(1, 8),
)
def test_the_brackets_of_a_day_add_up_to_exactly_one(
    mean: float, sd: float, bottom: int, count: int
) -> None:
    curve = Curve(mean, sd)
    chances = [Decimal(str(curve.probability(s))) for s in brackets(bottom, count)]
    assert sum(chances) == 1
    assert all(0 <= c <= 1 for c in chances)


def test_ends_follow_kalshis_rules() -> None:
    curve = Curve(63.0, 1.0)
    # "Greater than 62" starts at 63, "less than 63" ends at 62, "62 to 63" has both.
    assert curve.probability(greater(62)) == pytest.approx(1 - curve.at_most(62), abs=1e-4)
    assert curve.probability(less(63)) == pytest.approx(curve.at_most(62), abs=1e-4)
    both = curve.at_most(63) - curve.at_most(61)
    assert curve.probability(between(62, 63)) == pytest.approx(both, abs=1e-4)
    # Half degrees name the same whole degrees.
    assert curve.probability(greater(62.5)) == curve.probability(greater(62))
    assert curve.probability(less(62.5)) == curve.probability(less(63))


def test_cover_every_value() -> None:
    full = brackets(58)
    random.Random(1).shuffle(full)
    assert cover_every_value(full)
    assert not cover_every_value([])
    assert not cover_every_value(brackets(58)[:-1])  # nothing above
    assert not cover_every_value(brackets(58)[1:])  # nothing below
    assert not cover_every_value(brackets(58)[:2] + brackets(58)[3:])  # a gap
    assert not cover_every_value([*brackets(58), between(60, 61)])  # one twice


# --------------------------------------------------------------------- predictions


def test_a_prediction_comes_from_the_corrected_forecast() -> None:
    p = MODEL.predict(market(), view([signal()]), NOW)
    assert p is not None
    # 61 plus the winter bias; width 2.0 * sqrt(1 + 2 * 2**2).
    assert float(p.probability.value) == Curve(62.0, 6.0).probability(between(62, 63))
    assert (p.model, p.model_version) == ("weather_high", "t")
    assert p.as_of == FETCHED
    assert p.expires_at == CYCLE + timedelta(hours=9)
    assert isinstance(MODEL, Model)


def test_it_stops_on_the_morning_of_the_day() -> None:
    cutoff = datetime(2026, 12, 23, 12, tzinfo=UTC)  # 7 AM in New York
    run = signal(cutoff - timedelta(hours=5))
    just_before, at = cutoff - timedelta(minutes=1), cutoff
    p = MODEL.predict(market(), view([run], just_before), just_before)
    assert p is not None and p.expires_at == cutoff
    assert MODEL.predict(market(), view([run], at), at) is None


def test_the_cutoff_is_in_standard_time() -> None:
    summer = market(
        event_ticker="KXHIGHNY-26JUL01", close_time=datetime(2026, 7, 2, 4, 59, tzinfo=UTC)
    )
    run = signal(datetime(2026, 7, 1, 7, tzinfo=UTC), day="2026-07-01")
    now = datetime(2026, 7, 1, 11, 59, tzinfo=UTC)  # 7:59 on the clock
    assert MODEL.predict(summer, view([run], now), now) is not None


def test_a_missed_run_silences_it() -> None:
    late = CYCLE + timedelta(hours=9)
    assert MODEL.predict(market(), view([signal()], late), late) is None


def test_it_uses_the_newest_forecast_it_could_know() -> None:
    newer = signal(mean=70, fetched=NOW + timedelta(seconds=1))
    p = MODEL.predict(market(), view([newer, signal()]), NOW)
    assert p is not None and p.as_of == FETCHED


@pytest.mark.parametrize(
    "unknown",
    [
        market(series_ticker="KXRAINNY"),
        market(event_ticker="KXHIGHNY"),
        market().model_copy(update={"strike": None}),
        market(series_ticker="KXHIGHMIA"),  # no forecast for its station
        market(event_ticker="KXHIGHNY-26DEC30"),  # a day the forecast doesn't have
    ],
)
def test_other_markets_get_no_prediction(unknown: Market) -> None:
    assert MODEL.predict(unknown, view([signal()]), NOW) is None


def test_an_unlearned_lead_gets_no_prediction() -> None:
    assert MODEL.predict(market(), view([signal(lead_hours=53)]), NOW) is None


# --------------------------------------------------------------------- shipped parameters


def test_shipped_parameters_cover_every_city_and_run() -> None:
    parameters = Parameters.load()
    assert set(parameters.cities) == {c.station for c in CITIES}
    assert set(parameters.spread) == {17, 23, 29, 35, 41, 47}
    for city in CITIES:
        for lead in parameters.spread:
            curve = parameters.curve(city.station, DAY, lead, 60, 2)
            assert 55 < curve.mean < 65
            assert 0.5 < curve.sd < 6


def test_seasons() -> None:
    assert [season(date(2026, m, 1)) for m in (12, 2, 3, 6, 11)] == [
        "winter",
        "winter",
        "spring",
        "summer",
        "autumn",
    ]
