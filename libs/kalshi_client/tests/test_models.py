"""Order direction mapping and response parsing."""

import uuid
from decimal import Decimal

import pytest
from pydantic import ValidationError

from common.enums import Action, MarketStatus, Side
from common.money import Price
from kalshi_client.models import (
    Balance,
    BookSide,
    Market,
    Order,
    build_order_request,
    format_count,
    normalize_market_status,
)


@pytest.mark.parametrize(
    ("side", "action", "price", "book_side", "yes_price"),
    [
        (Side.YES, Action.BUY, "0.40", BookSide.BID, "0.4000"),
        (Side.YES, Action.SELL, "0.40", BookSide.ASK, "0.4000"),
        (Side.NO, Action.BUY, "0.30", BookSide.ASK, "0.7000"),  # buy NO = sell YES at 1-q
        (Side.NO, Action.SELL, "0.30", BookSide.BID, "0.7000"),
    ],
)
def test_direction_mapping_to_yes_leg(
    side: Side, action: Action, price: str, book_side: BookSide, yes_price: str
) -> None:
    req = build_order_request(
        ticker="T",
        side=side,
        action=action,
        price=Price(price),
        count=3,
        client_order_id=uuid.UUID(int=1),
    )
    body = req.to_body()
    assert body["side"] == book_side.value
    assert body["price"] == yes_price
    assert body["count"] == "3.00"
    assert body["self_trade_prevention_type"] == "taker_at_cross"
    assert "order_group_id" not in body  # None fields are omitted


@pytest.mark.parametrize("bad", ["0", "1"])
def test_limit_price_must_be_inside_zero_one(bad: str) -> None:
    with pytest.raises(ValueError, match="strictly between"):
        build_order_request(
            ticker="T", side=Side.YES, action=Action.BUY, price=Price(bad),
            count=1, client_order_id=uuid.uuid4(),
        )  # fmt: skip


def test_count_format() -> None:
    assert format_count(1) == "1.00"
    assert format_count(Decimal("2.5")) == "2.50"
    for bad in (Decimal("0.001"), 0, -1):
        with pytest.raises(ValueError):
            format_count(bad)
    with pytest.raises(ValueError):
        format_count(1.5)  # type: ignore[arg-type]


def test_market_ignores_unknown_fields_and_rejects_float_prices() -> None:
    m = Market.model_validate(
        {"ticker": "T", "event_ticker": "E", "status": "active", "brand_new_field": [1]}
    )
    assert m.normalized_status() is MarketStatus.OPEN
    with pytest.raises(ValidationError):
        Market.model_validate(
            {"ticker": "T", "event_ticker": "E", "status": "active", "yes_bid_dollars": 0.4}
        )


@pytest.mark.parametrize(
    ("kalshi", "ours"),
    [
        ("initialized", MarketStatus.UNOPENED),
        ("active", MarketStatus.OPEN),
        ("inactive", MarketStatus.PAUSED),
        ("closed", MarketStatus.CLOSED),
        ("determined", MarketStatus.DETERMINED),
        ("finalized", MarketStatus.SETTLED),
    ],
)
def test_market_status_mapping(kalshi: str, ours: MarketStatus) -> None:
    assert normalize_market_status(kalshi) is ours


def test_unknown_market_status_is_an_error() -> None:
    with pytest.raises(ValueError, match="unknown"):
        normalize_market_status("mystery")


def test_order_parses_fixed_point_fields() -> None:
    order = Order.model_validate(
        {
            "order_id": "o", "ticker": "T", "status": "resting", "outcome_side": "no",
            "book_side": "ask", "yes_price_dollars": "0.7000", "no_price_dollars": "0.3000",
            "fill_count_fp": "0.50", "remaining_count_fp": "1.50", "initial_count_fp": "2.00",
            "maker_fees_dollars": "0.000125",
        }
    )  # fmt: skip
    assert order.outcome_side is Side.NO and order.book_side is BookSide.ASK
    assert order.fill_count_fp == Decimal("0.50")
    assert order.maker_fees_dollars == Decimal("0.000125")  # exact, beyond 4 places


def test_balance_per_exchange_shard() -> None:
    balance = Balance.model_validate(
        {
            "balance": 10000,
            "balance_breakdown": [
                {"exchange_index": 0, "balance": "100.0000"},
                {"exchange_index": 1, "balance": "0.0000"},
            ],
        }
    )
    assert balance.shard_balance(0) == Decimal("100.0000")
    assert balance.shard_balance(1) == 0
    assert balance.shard_balance(7) == 0  # unlisted shard: nothing available


def test_market_exchange_index_and_order_routing() -> None:
    market = Market.model_validate(
        {"ticker": "T", "event_ticker": "E", "status": "active", "exchange_index": 2}
    )
    assert market.exchange_index == 2
    req = build_order_request(
        ticker="T", side=Side.YES, action=Action.BUY, price=Price("0.01"), count=1,
        client_order_id=uuid.uuid4(), exchange_index=market.exchange_index,
    )  # fmt: skip
    assert req.to_body()["exchange_index"] == 2
