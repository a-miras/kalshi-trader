"""Final daily highs, as Kalshi settled them.

Kalshi settles the daily-high markets on The Weather Company's number and publishes it
on every settled market (``expiration_value``). It is public, so no key is needed.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime

from kalshi_client.models import Market
from weather.cities import BY_SERIES, City, event_day

__all__ = ["FinalHigh", "final_highs"]

_NUMBER = re.compile(r"^-?\d+(\.\d+)?$")


@dataclass(frozen=True, slots=True)
class FinalHigh:
    city: City
    day: date
    high_f: int
    event_ticker: str
    settled_at: datetime | None


def final_highs(markets: Iterable[Market]) -> list[FinalHigh]:
    """The final high of each settled event in ``markets``, oldest first.

    An event is left out if its value isn't a whole number (a few older ones name the
    winning bracket instead) or its markets disagree.
    """
    found: dict[str, FinalHigh | None] = {}
    for market in markets:
        raw = market.raw()
        value = str(raw.get("expiration_value") or "")
        city = BY_SERIES.get(market.event_ticker.partition("-")[0])
        day = event_day(market.event_ticker)
        if city is None or day is None or not _NUMBER.match(value) or float(value) % 1:
            continue
        high = FinalHigh(city, day, int(float(value)), market.event_ticker, market.settlement_ts)
        known = found.setdefault(market.event_ticker, high)
        if known is not None and known.high_f != high.high_f:
            found[market.event_ticker] = None
    return sorted(
        (h for h in found.values() if h is not None), key=lambda h: (h.day, h.city.station)
    )
