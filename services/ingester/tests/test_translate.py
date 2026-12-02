"""Kalshi wire formats → our events."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from common.enums import MarketStatus, Side
from common.money import Count, Price
from ingester.translate import book_event, status_from_lifecycle, trade_from_rest, trade_from_ws
from kalshi_client.models import Trade
from kalshi_client.orderbook import LocalOrderbook

TICKER = "KXHIGHNY-26DEC01-B45.5"
NOW = datetime(2026, 12, 1, 11, 0, tzinfo=UTC)


def _book() -> LocalOrderbook:
    book = LocalOrderbook(TICKER)
    book.apply_snapshot(
        [(Price("0.40"), Decimal("25")), (Price("0.42"), Decimal("10.50"))],
        [(Price("0.55"), Decimal("5"))],
    )
    return book


def test_book_event_lists_levels_best_first_with_exact_counts() -> None:
    event = book_event(_book(), 12, NOW)
    assert [(lvl.price, lvl.count) for lvl in event.yes_bids] == [
        (Price("0.42"), Count("10.50")),
        (Price("0.40"), Count(25)),
    ]
    assert event.best_yes_ask() == Price("0.45")
    assert event.seq == 12 and event.received_ts == NOW


def test_book_event_refuses_an_unsynced_book() -> None:
    book = _book()
    book.mark_unsynced()
    with pytest.raises(ValueError, match="not synced"):
        book_event(book, 1, NOW)


def test_missing_seq_becomes_zero() -> None:
    assert book_event(_book(), -1, NOW).seq == 0


WS_TRADE = {
    "trade_id": "d91bc706-ee49-470d-82d8-11418bda6fed",
    "market_ticker": TICKER,
    "yes_price_dollars": "0.3600",
    "no_price_dollars": "0.6400",
    "count_fp": "136.50",
    "taker_side": "no",
    "taker_outcome_side": "no",
    "taker_book_side": "ask",
    "is_block_trade": False,
    "ts": 1764586800,
    "ts_ms": 1764586800123,
}


def test_trade_from_ws() -> None:
    trade = trade_from_ws(WS_TRADE)
    assert trade.count == Count("136.50")
    assert trade.yes_price == Price("0.36")
    assert trade.taker_side is Side.NO
    assert trade.exchange_ts == datetime(2025, 12, 1, 11, 0, 0, 123000, tzinfo=UTC)


def test_trade_from_ws_falls_back_to_seconds_and_old_taker_field() -> None:
    msg = {k: v for k, v in WS_TRADE.items() if k not in ("ts_ms", "taker_outcome_side")}
    trade = trade_from_ws(msg)
    assert trade.exchange_ts == datetime(2025, 12, 1, 11, 0, tzinfo=UTC)
    assert trade.taker_side is Side.NO


@pytest.mark.parametrize("missing", ["trade_id", "count_fp", "taker_side"])
def test_malformed_trade_raises_value_error(missing: str) -> None:
    msg = {k: v for k, v in WS_TRADE.items() if k != missing}
    if missing == "taker_side":
        msg.pop("taker_outcome_side")
    with pytest.raises(ValueError):
        trade_from_ws(msg)


def test_trade_from_rest() -> None:
    rest = Trade.model_validate(
        {
            "trade_id": "t-9",
            "ticker": TICKER,
            "count_fp": "0.50",
            "yes_price_dollars": "0.4100",
            "no_price_dollars": "0.5900",
            "taker_outcome_side": "yes",
            "taker_book_side": "bid",
            "created_time": "2026-12-01T11:00:00Z",
            "is_block_trade": False,
        }
    )
    trade = trade_from_rest(rest)
    assert (trade.market_ticker, trade.count, trade.taker_side) == (TICKER, Count("0.5"), Side.YES)
    assert trade.exchange_ts == NOW


@pytest.mark.parametrize(
    ("event_type", "result", "expected"),
    [
        ("activated", None, MarketStatus.OPEN),
        ("deactivated", None, MarketStatus.PAUSED),
        ("determined", "yes", MarketStatus.DETERMINED),
        ("settled", "no", MarketStatus.SETTLED),
    ],
)
def test_lifecycle_status(event_type: str, result: str | None, expected: MarketStatus) -> None:
    msg = {"market_ticker": TICKER, "event_type": event_type}
    if result:
        msg["result"] = result
    change = status_from_lifecycle(msg)
    assert change is not None and change.status is expected
    assert change.result == (Side(result) if result else None)


@pytest.mark.parametrize("event_type", ["created", "close_date_updated", "metadata_updated"])
def test_lifecycle_without_status_change(event_type: str) -> None:
    assert status_from_lifecycle({"market_ticker": TICKER, "event_type": event_type}) is None


def test_result_is_ignored_unless_resolved() -> None:
    change = status_from_lifecycle(
        {"market_ticker": TICKER, "event_type": "activated", "result": "yes"}
    )
    assert change is not None and change.result is None
