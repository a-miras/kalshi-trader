"""Comparing our records with Kalshi's: each check finds what it should, and only that."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from common.enums import Side
from common.money import Count
from kalshi_client.models import Fill, MarketPosition, Settlement
from portfolio.checks import (
    OrderFills,
    check_fills,
    check_orders,
    check_positions,
    check_settlements,
    trade_from_kalshi,
)
from portfolio.ledger import Result, build

T0 = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
M = "HIGHNY-A-1"
DAY = timedelta(days=1)


def kalshi_fill(**changes: Any) -> Fill:
    values = {
        "fill_id": "f1",
        "order_id": "o1",
        "ticker": M,
        "outcome_side": "yes",
        "book_side": "bid",
        "count_fp": "10.00",
        "yes_price_dollars": "0.4000",
        "is_taker": True,
        "fee_cost": "0.1700",
        "created_time": T0,
    }
    return Fill.model_validate(values | changes)


FILL = kalshi_fill()
OURS = {"f1": trade_from_kalshi(FILL)}
LEDGERS = build(OURS.values(), {})


def position(**changes: Any) -> MarketPosition:
    values = {
        "ticker": M,
        "position_fp": "10.00",
        "fees_paid_dollars": "0.1700",
        "realized_pnl_dollars": "0",
        "market_exposure_dollars": "4.0000",
    }
    return MarketPosition.model_validate(values | changes)


def settlement(**changes: Any) -> Settlement:
    values = {
        "ticker": M,
        "market_result": "yes",
        "revenue": 1000,
        "fee_cost": "0.1700",
        "settled_time": T0 + DAY,
    }
    return Settlement.model_validate(values | changes)


def test_direction_comes_from_the_book_side() -> None:
    assert trade_from_kalshi(FILL).change == 10
    assert trade_from_kalshi(kalshi_fill(book_side="ask", outcome_side="no")).change == -10


def test_orders_must_match_their_fills() -> None:
    good = OrderFills("a", Decimal(5), Decimal(5))
    assert check_orders([good]) == []
    [problem] = check_orders([good, OrderFills("b", Decimal(5), Decimal(3))])
    assert problem.key == "order:b"


def test_fills_must_be_identical() -> None:
    assert check_fills(OURS, ["o1"], [FILL], T0) == []
    for other in (
        kalshi_fill(fee_cost="0.1800"),
        kalshi_fill(yes_price_dollars="0.4100"),
        kalshi_fill(count_fp="9.00"),
        kalshi_fill(book_side="ask"),
    ):
        [problem] = check_fills(OURS, ["o1"], [other], T0)
        assert "differs" in problem.text


def test_missing_fills_are_found_on_both_sides() -> None:
    [ours_only] = check_fills(OURS, ["o1"], [], T0)
    assert "Kalshi doesn't list" in ours_only.text
    assert check_fills(OURS, ["o1"], [], T0 + DAY) == [], "too old for Kalshi's list"
    [theirs_only] = check_fills({}, ["o1"], [FILL], T0)
    assert "no record" in theirs_only.text
    assert check_fills({}, [], [FILL], T0) == [], "not our order"


def test_positions_and_fees() -> None:
    assert check_positions(LEDGERS, [position(), position(ticker="BY-HAND")]) == []
    assert [p.key for p in check_positions(LEDGERS, [])] == [f"position:{M}"]
    assert len(check_positions(LEDGERS, [position(position_fp="9.00")])) == 1
    assert [p.key for p in check_positions(LEDGERS, [position(fees_paid_dollars="0.18")])] == [
        f"fees:{M}"
    ]


def test_settlements() -> None:
    results = {M: Result(Side.YES, T0 + DAY)}
    ledgers = build(OURS.values(), results)

    def check(*theirs: Settlement, since: datetime = T0) -> int:
        return len(check_settlements(ledgers, results, theirs, since))

    assert check(settlement()) == 0
    assert check(settlement(revenue=999)) == 1
    assert check(settlement(market_result="no")) == 1
    assert check(settlement(fee_cost="0.20")) == 1
    assert check() == 1
    assert check(since=T0 + 2 * DAY) == 0
    assert check_positions(ledgers, []) == [], "settled markets aren't open positions"


def test_a_market_that_was_sold_out_needs_no_payout() -> None:
    sold = replace(OURS["f1"], trade_id="f2", change=Decimal(-10))
    results = {M: Result(Side.YES, T0 + DAY)}
    ledgers = build([OURS["f1"], sold], results)
    assert ledgers[M].settled is not None and ledgers[M].position == Count(0)
    assert check_settlements(ledgers, results, [], T0) == []
