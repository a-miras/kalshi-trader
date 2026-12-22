"""The cities the bot follows, and the day each market is about.

A Kalshi weather day runs from midnight to midnight in **local standard time**, all
year. During daylight saving time it therefore starts at 1 AM on the clock.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

__all__ = ["BY_SERIES", "BY_STATION", "CITIES", "City", "event_day"]


@dataclass(frozen=True, slots=True)
class City:
    name: str
    series: str
    """Kalshi's daily-high series."""
    station: str
    """The settlement station's ICAO id."""
    ghcn: str
    """The same station in NOAA's daily climate records (GHCN-Daily)."""
    standard_offset: int
    """Hours from UTC in local standard time."""

    def day_start(self, day: date) -> datetime:
        """When the weather day starts, in UTC."""
        return datetime.combine(day, time(), UTC) - timedelta(hours=self.standard_offset)

    def local_day(self, now: datetime) -> date:
        """The weather day in progress at ``now``."""
        return (now.astimezone(UTC) + timedelta(hours=self.standard_offset)).date()


CITIES = (
    City("New York", "KXHIGHNY", "KNYC", "USW00094728", -5),
    City("Chicago", "KXHIGHCHI", "KMDW", "USW00014819", -6),
    City("Miami", "KXHIGHMIA", "KMIA", "USW00012839", -5),
    City("Austin", "KXHIGHAUS", "KAUS", "USW00013904", -6),
    City("Los Angeles", "KXHIGHLAX", "KLAX", "USW00023174", -8),
    City("Denver", "KXHIGHDEN", "KDEN", "USW00003017", -7),
    City("Philadelphia", "KXHIGHPHIL", "KPHL", "USW00013739", -5),
)
BY_SERIES = {c.series: c for c in CITIES}
BY_STATION = {c.station: c for c in CITIES}

_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
_EVENT = re.compile(r"^[A-Z0-9]+-(\d{2})([A-Z]{3})(\d{2})$")


def event_day(event_ticker: str) -> date | None:
    """The day in an event ticker: ``KXHIGHNY-26DEC23`` is December 23, 2026."""
    match = _EVENT.match(event_ticker)
    if match is None or match[2] not in _MONTHS:
        return None
    try:
        return date(2000 + int(match[1]), _MONTHS.index(match[2]) + 1, int(match[3]))
    except ValueError:
        return None
