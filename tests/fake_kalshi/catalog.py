"""A small fake Kalshi catalog: one NYC high-temperature event and its order books."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

SERIES = "KXHIGHNY"
EVENT = "KXHIGHNY-26DEC01"
T1 = "KXHIGHNY-26DEC01-B45.5"
T2 = "KXHIGHNY-26DEC01-B47.5"
CLOSED = "KXHIGHNY-26DEC01-B43.5"
NOW = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)


def books() -> dict[str, dict[str, dict[str, Decimal]]]:
    return {
        T1: {
            "yes": {"0.4000": Decimal("25.00"), "0.4200": Decimal("10.00")},
            "no": {"0.5500": Decimal("5.00")},
        },
        T2: {"yes": {"0.1000": Decimal("3.50")}, "no": {"0.8500": Decimal("12.00")}},
    }


def market(ticker: str, status: str = "active", **extra: Any) -> dict[str, Any]:
    return {
        "ticker": ticker,
        "event_ticker": EVENT,
        "status": status,
        "title": f"NYC high {ticker[-5:]}",
        "yes_sub_title": ticker[-5:],
        "open_time": (NOW - timedelta(hours=12)).isoformat(),
        "close_time": (NOW + timedelta(hours=12)).isoformat(),
        "rules_primary": "Settles on the NWS Daily Climate Report for Central Park.",
        "some_new_field": {"kept": True},
        **extra,
    }


def catalog() -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    series = {
        SERIES: {
            "ticker": SERIES,
            "title": "Highest temperature in NYC",
            "category": "Climate and Weather",
            "frequency": "daily",
            "fee_type": "quadratic",
            "fee_multiplier": 1,
        }
    }
    events = [
        {
            "event_ticker": EVENT,
            "series_ticker": SERIES,
            "title": "Highest temperature in NYC on Dec 1, 2026",
            "sub_title": "On Dec 1, 2026",
            "category": "Climate and Weather",
            "mutually_exclusive": True,
            "strike_date": (NOW + timedelta(hours=12)).isoformat(),
            "markets": [
                market(T1),
                market(T2),
                market(CLOSED, status="determined", result="no"),
                market("KXHIGHNY-26DEC01-NOCLOSE", close_time=None),
            ],
        }
    ]
    return series, events
