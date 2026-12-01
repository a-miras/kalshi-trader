"""Catalog sync: series → events → markets from REST into the reference tables."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from common.enums import MarketStatus, Side
from common.logs import get_logger
from ingester.store import MarketDataStore
from kalshi_client.models import Event, Market, Series
from kalshi_client.rest import KalshiRestClient

__all__ = [
    "LIVE_STATUSES",
    "CatalogSnapshot",
    "event_values",
    "market_values",
    "series_values",
    "sync_catalog",
]

log = get_logger(__name__)

LIVE_STATUSES = frozenset({MarketStatus.UNOPENED, MarketStatus.OPEN, MarketStatus.PAUSED})
"""Markets in these states get their books streamed: they trade now or may soon."""


@dataclass(frozen=True)
class CatalogSnapshot:
    """What one sync found."""

    series: tuple[str, ...]
    events: tuple[str, ...]
    markets: dict[str, MarketStatus] = field(default_factory=dict)
    skipped: tuple[str, ...] = ()
    """Markets that couldn't be stored (for example, no close time)."""

    def live_tickers(self) -> tuple[str, ...]:
        """Markets to stream, sorted for a stable subscription order."""
        return tuple(sorted(t for t, s in self.markets.items() if s in LIVE_STATUSES))


def series_values(series: Series, fetched_at: datetime) -> dict[str, Any]:
    """The ``series`` row. ``maker_fee_multiplier`` is left to its default here: the
    fee model (WP1.4) owns how Kalshi's fee fields map onto it, and ``raw`` keeps them."""
    return {
        "ticker": series.ticker,
        "title": series.title,
        "category": series.category,
        "frequency": series.frequency,
        "raw": series.raw(),
        "fetched_at": fetched_at,
    }


def event_values(event: Event, fetched_at: datetime) -> dict[str, Any]:
    raw = event.raw()
    raw.pop("markets", None)  # stored as their own rows
    return {
        "event_ticker": event.event_ticker,
        "series_ticker": event.series_ticker,
        "title": event.title,
        "sub_title": event.sub_title,
        "category": event.category,
        "mutually_exclusive": event.mutually_exclusive,
        "strike_date": event.strike_date,
        "raw": raw,
        "fetched_at": fetched_at,
    }


def market_values(
    market: Market, event: Event, category: str | None, fetched_at: datetime
) -> dict[str, Any]:
    """The ``markets`` row. Raises ValueError if the market can't be stored."""
    if market.close_time is None:
        raise ValueError(f"{market.ticker}: no close_time")
    status = market.normalized_status()
    resolved = status in (MarketStatus.DETERMINED, MarketStatus.SETTLED)
    result = Side(market.result) if resolved and market.result in ("yes", "no") else None
    return {
        "ticker": market.ticker,
        "event_ticker": event.event_ticker,
        "series_ticker": event.series_ticker,
        "title": market.title or market.yes_sub_title or market.ticker,
        "subtitle": market.yes_sub_title or market.subtitle,
        "category": category,
        "status": status,
        "result": result,
        "open_time": market.open_time,
        "close_time": market.close_time,
        "rules_primary": market.rules_primary,
        "rules_secondary": market.rules_secondary,
        "raw": market.raw(),
        "fetched_at": fetched_at,
    }


async def sync_catalog(
    rest: KalshiRestClient,
    store: MarketDataStore,
    series_tickers: Sequence[str],
    now: datetime,
) -> CatalogSnapshot:
    """Fetch each series and its open events (with markets) and upsert them all."""
    series_rows: list[dict[str, Any]] = []
    event_rows: list[dict[str, Any]] = []
    market_rows: list[dict[str, Any]] = []
    statuses: dict[str, MarketStatus] = {}
    skipped: list[str] = []
    for ticker in series_tickers:
        series = await rest.get_series(ticker)
        series_rows.append(series_values(series, now))
        async for event in rest.iter_events(
            series_ticker=ticker, status="open", with_nested_markets=True
        ):
            event_rows.append(event_values(event, now))
            category = event.category or series.category
            for market in event.markets:
                try:
                    row = market_values(market, event, category, now)
                except ValueError as exc:
                    log.warning("market skipped", market=market.ticker, error=str(exc))
                    skipped.append(market.ticker)
                    continue
                market_rows.append(row)
                statuses[market.ticker] = row["status"]
    await store.upsert_catalog(series_rows, event_rows, market_rows)
    snapshot = CatalogSnapshot(
        series=tuple(r["ticker"] for r in series_rows),
        events=tuple(r["event_ticker"] for r in event_rows),
        markets=statuses,
        skipped=tuple(skipped),
    )
    log.info(
        "catalog synced",
        series=len(snapshot.series),
        events=len(snapshot.events),
        markets=len(statuses),
        live=len(snapshot.live_tickers()),
        skipped=len(skipped),
    )
    return snapshot
