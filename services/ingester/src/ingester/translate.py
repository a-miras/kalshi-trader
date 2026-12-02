"""Pure conversions from Kalshi's wire formats to our events. No I/O."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from common.enums import MarketStatus, Side
from common.events import Book, MarketStatusChanged, PriceLevel, PublicTrade
from common.money import Count, Price
from kalshi_client.models import Trade
from kalshi_client.orderbook import LocalOrderbook

__all__ = [
    "LIFECYCLE_STATUS",
    "book_event",
    "status_from_lifecycle",
    "trade_from_rest",
    "trade_from_ws",
]

LIFECYCLE_STATUS: dict[str, MarketStatus] = {
    "activated": MarketStatus.OPEN,
    "deactivated": MarketStatus.PAUSED,
    "closed": MarketStatus.CLOSED,
    "determined": MarketStatus.DETERMINED,
    "settled": MarketStatus.SETTLED,
}
"""``market_lifecycle_v2`` event types that change a market's status. Others
(``created``, ``close_date_updated``, ``metadata_updated``, ...) don't."""


def book_event(book: LocalOrderbook, seq: int, received_ts: datetime) -> Book:
    """The ``book.updated`` payload for a synced local book.

    ``seq`` is the WebSocket sequence number of the last applied message; it
    restarts after a reconnect, so order snapshots by ``received_ts``.
    """
    if not book.synced:
        raise ValueError(f"{book.market_ticker}: book is not synced; never publish it")

    def levels(side: Side) -> tuple[PriceLevel, ...]:
        return tuple(
            PriceLevel(price=price, count=Count(count)) for price, count in book.bids(side)
        )

    return Book(
        market_ticker=book.market_ticker,
        seq=max(seq, 0),
        yes_bids=levels(Side.YES),
        no_bids=levels(Side.NO),
        received_ts=received_ts,
    )


def _ms(value: Any) -> datetime:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"expected integer milliseconds, got {value!r}")
    return datetime.fromtimestamp(value / 1000, UTC)


def trade_from_ws(msg: Mapping[str, Any]) -> PublicTrade:
    """A ``trade`` channel message → ``trade.public``. Raises ValueError if malformed."""
    try:
        taker = msg.get("taker_outcome_side") or msg["taker_side"]
        exchange_ts = _ms(msg["ts_ms"]) if "ts_ms" in msg else _seconds(msg["ts"])
        return PublicTrade(
            market_ticker=msg["market_ticker"],
            trade_id=msg["trade_id"],
            yes_price=Price(msg["yes_price_dollars"]),
            count=Count(msg["count_fp"]),
            taker_side=Side(taker),
            exchange_ts=exchange_ts,
        )
    except (KeyError, TypeError) as exc:
        raise ValueError(f"malformed trade message: {exc!r}") from exc


def _seconds(value: Any) -> datetime:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"expected integer seconds, got {value!r}")
    return datetime.fromtimestamp(value, UTC)


def trade_from_rest(trade: Trade) -> PublicTrade:
    """A ``GET /markets/trades`` item → ``trade.public`` (used to backfill gaps)."""
    return PublicTrade(
        market_ticker=trade.ticker,
        trade_id=trade.trade_id,
        yes_price=trade.yes_price_dollars,
        count=Count(trade.count_fp),
        taker_side=trade.taker(),
        exchange_ts=trade.created_time,
    )


def status_from_lifecycle(msg: Mapping[str, Any]) -> MarketStatusChanged | None:
    """A ``market_lifecycle_v2`` message → ``market.status``, or None if the status
    didn't change (or the message isn't about a market)."""
    status = LIFECYCLE_STATUS.get(str(msg.get("event_type")))
    ticker = msg.get("market_ticker")
    if status is None or not isinstance(ticker, str):
        return None
    result = msg.get("result")
    resolved = status in (MarketStatus.DETERMINED, MarketStatus.SETTLED)
    return MarketStatusChanged(
        market_ticker=ticker,
        status=status,
        result=Side(result) if resolved and result in ("yes", "no") else None,
    )
