"""Which day an event is about, and when that day starts."""

from datetime import UTC, date, datetime

import pytest

from weather.cities import BY_STATION, event_day


def test_event_day() -> None:
    assert event_day("KXHIGHNY-26DEC23") == date(2026, 12, 23)


@pytest.mark.parametrize("ticker", ["KXHIGHNY", "KXHIGHNY-26XYZ23", "KXHIGHNY-26FEB30", "A-26DEC1"])
def test_other_tickers_have_no_day(ticker: str) -> None:
    assert event_day(ticker) is None


def test_the_weather_day_follows_standard_time_in_summer_too() -> None:
    new_york = BY_STATION["KNYC"]
    assert new_york.day_start(date(2026, 7, 1)) == datetime(2026, 7, 1, 5, tzinfo=UTC)
    # 00:30 on the clock in New York is still the day before.
    assert new_york.local_day(datetime(2026, 7, 1, 4, 30, tzinfo=UTC)) == date(2026, 6, 30)
