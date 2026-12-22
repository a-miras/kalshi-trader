"""The paper fill simulator: queue position, taking, fees, and never too generous."""

from __future__ import annotations

import itertools
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from common.enums import Action, OrderStatus, Side
from common.events import Book, PriceLevel, PublicTrade
from common.fees import Fees
from common.money import Count, Money, Price
from execution.orders import Order, Report
from execution.paper import PaperExchange

T0 = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
M = "HIGHNY-A-1"
MAKER_FEES = Fees(maker=Decimal("0.0175"))
_ids = itertools.count()


def levels(*pairs: tuple[str, str]) -> tuple[PriceLevel, ...]:
    return tuple(PriceLevel(price=Price(p), count=Count(c)) for p, c in pairs)


def book(
    yes: tuple[tuple[str, str], ...] = (("0.40", "10"), ("0.39", "50")),
    no: tuple[tuple[str, str], ...] = (("0.55", "8"), ("0.54", "20")),
    at: datetime = T0,
) -> Book:
    """YES 40c bid for 10, 45c ask for 8, 46c ask for 20 more."""
    return Book(market_ticker=M, seq=1, yes_bids=levels(*yes), no_bids=levels(*no), received_ts=at)


def order(
    price: str = "0.40",
    count: int = 5,
    *,
    side: Side = Side.YES,
    action: Action = Action.BUY,
    post_only: bool = True,
    fees: Fees | None = Fees(),  # noqa: B008
) -> Order:
    return Order(
        client_order_id=uuid.uuid4(),
        intent_id=uuid.uuid4(),
        market_ticker=M,
        side=side,
        action=action,
        limit_price=Price(price),
        count=Count(count),
        filled=Count(0),
        post_only=post_only,
        status=OrderStatus.SUBMITTED,
        exchange_order_id=None,
        created_at=T0,
        correlation_id=uuid.uuid4(),
        fees=fees,
    )


def trade(yes_price: str, count: str, taker: Side = Side.NO, seconds: float = 1) -> PublicTrade:
    return PublicTrade(
        market_ticker=M,
        trade_id=f"t{next(_ids)}",
        yes_price=Price(yes_price),
        count=Count(count),
        taker_side=taker,
        exchange_ts=T0 + timedelta(seconds=seconds),
    )


def exchange(b: Book | None = None) -> PaperExchange:
    e = PaperExchange(timedelta(seconds=5))
    e.on_book(b or book())
    return e


def filled(reports: list[Report]) -> float:
    """Contracts filled. A float so that tests can compare it with plain numbers."""
    return float(sum(f.count.value for r in reports for f in r.fills))


# ----------------------------------------------------------------- resting


def test_a_resting_order_waits_behind_the_queue() -> None:
    e, o = exchange(), order()
    assert e.place(o, T0).status is OrderStatus.RESTING
    assert e.on_trade(trade("0.40", "7")) == []  # 3 still ahead
    [partial] = e.on_trade(trade("0.40", "5"))
    assert (partial.status, filled([partial])) == (OrderStatus.RESTING, 2)
    [rest] = e.on_trade(trade("0.40", "100"))
    assert (rest.status, filled([rest])) == (OrderStatus.EXECUTED, 3)
    assert e.on_trade(trade("0.40", "100")) == []
    [fill] = rest.fills
    assert (fill.price, fill.is_taker, fill.fee) == (Price("0.40"), False, Money(0))


def test_an_order_that_improves_the_price_is_first() -> None:
    e = exchange()
    e.place(order("0.41"), T0)
    assert filled(e.on_trade(trade("0.41", "2"))) == 2


def test_a_trade_through_our_price_fills_us_despite_the_queue() -> None:
    e = exchange()
    e.place(order(), T0)
    [report] = e.on_trade(trade("0.39", "4"))
    assert filled([report]) == 4
    assert report.fills[0].price == Price("0.40")  # our price, not the trade's


@pytest.mark.parametrize(
    "t",
    [
        trade("0.41", "100"),  # better price than ours: never reached us
        trade("0.40", "100", taker=Side.YES),  # hit the other side of the book
        trade("0.40", "100", seconds=0),  # not after our order
        trade("0.40", "100", seconds=-3),
    ],
)
def test_trades_that_cannot_fill_us(t: PublicTrade) -> None:
    e = exchange()
    e.place(order(), T0)
    assert e.on_trade(t) == []


def test_canceled_contracts_ahead_do_not_move_us_up() -> None:
    e = exchange()
    e.place(order(), T0)
    e.on_book(book(yes=(("0.40", "1"),), at=T0 + timedelta(seconds=1)))
    assert e.on_trade(trade("0.40", "9", seconds=2)) == []


@pytest.mark.parametrize(
    ("side", "action", "price", "hit"),
    [
        # A NO bid at 55c is hit by YES buyers paying 45c.
        (Side.NO, Action.BUY, "0.55", trade("0.45", "10", taker=Side.YES)),
        (Side.YES, Action.SELL, "0.45", trade("0.45", "10", taker=Side.YES)),
        (Side.NO, Action.SELL, "0.60", trade("0.40", "12", taker=Side.NO)),
    ],
)
def test_every_side_and_action_rests_on_the_right_side(
    side: Side, action: Action, price: str, hit: PublicTrade
) -> None:
    e = exchange()
    assert e.place(order(price, side=side, action=action), T0).status is OrderStatus.RESTING
    [report] = e.on_trade(hit)
    assert filled([report]) == 2  # 8 or 10 were ahead
    assert report.fills[0].price == Price(price)


def test_one_trade_is_shared_between_our_orders() -> None:
    e = exchange()
    first, second = order("0.42"), order("0.41")
    e.place(second, T0)
    e.place(first, T0)
    reports = e.on_trade(trade("0.41", "7"))
    assert [(r.client_order_id, filled([r])) for r in reports] == [
        (first.client_order_id, 5),
        (second.client_order_id, 2),
    ]


def test_post_only_never_takes() -> None:
    e = exchange()
    report = e.place(order("0.45"), T0)
    assert (report.status, report.reason) == (OrderStatus.REJECTED, "post only cross")


def test_a_canceled_order_no_longer_fills() -> None:
    e, o = exchange(), order("0.41")
    e.place(o, T0)
    assert e.cancel(o, "why", T0).reason == "why"
    assert o.client_order_id not in e
    assert e.on_trade(trade("0.30", "100")) == []


# ----------------------------------------------------------------- taking


def test_taking_walks_the_book_up_to_the_limit() -> None:
    report = exchange().place(order("0.46", 10, post_only=False), T0)
    assert report.status is OrderStatus.EXECUTED
    assert [(f.price, f.count) for f in report.fills] == [
        (Price("0.45"), Count(8)),
        (Price("0.46"), Count(2)),
    ]
    assert all(f.is_taker for f in report.fills)


def test_what_cannot_fill_at_once_is_canceled() -> None:
    e, o = exchange(), order("0.45", 10, post_only=False)
    report = e.place(o, T0)
    assert (report.status, filled([report])) == (OrderStatus.CANCELED, 8)
    assert o.client_order_id not in e


def test_selling_takes_the_bids() -> None:
    report = exchange().place(order("0.39", 12, action=Action.SELL, post_only=False), T0)
    assert [(f.price, f.count) for f in report.fills] == [
        (Price("0.40"), Count(10)),
        (Price("0.39"), Count(2)),
    ]


def test_the_same_contracts_cannot_be_taken_twice() -> None:
    e = exchange()
    assert filled([e.place(order("0.45", 6, post_only=False), T0)]) == 6
    e.on_book(book(at=T0 + timedelta(seconds=1)))  # the real book doesn't know about us
    assert filled([e.place(order("0.45", 6, post_only=False), T0)]) == 2
    e.on_book(book(no=(("0.54", "20"),), at=T0 + timedelta(seconds=2)))  # level gone
    e.on_book(book(at=T0 + timedelta(seconds=3)))  # and back: new contracts
    assert filled([e.place(order("0.45", 6, post_only=False), T0)]) == 6


# ----------------------------------------------------------------- refusals


def test_no_book_a_stale_book_or_unknown_fees_mean_no_order() -> None:
    empty = PaperExchange(timedelta(seconds=5))
    assert empty.place(order(), T0).status is OrderStatus.REJECTED
    late = exchange().place(order(), T0 + timedelta(seconds=5))
    assert (late.status, late.reason) == (OrderStatus.REJECTED, "no fresh order book")
    assert exchange().place(order(fees=None), T0).status is OrderStatus.REJECTED


def test_an_older_book_is_ignored() -> None:
    e = exchange()
    e.on_book(book(no=(("0.99", "1000"),), at=T0 - timedelta(seconds=1)))
    assert filled([e.place(order("0.45", 1, post_only=False), T0)]) == 1


# ----------------------------------------------------------------- fees and properties


@given(
    cents=st.integers(1, 99),
    parts=st.lists(st.integers(1, 40), min_size=1, max_size=6),
    action=st.sampled_from(Action),
)
def test_fees_over_partial_fills_match_one_fill(
    cents: int, parts: list[int], action: Action
) -> None:
    """On whole cents and contracts, splitting an order doesn't change its fee."""
    total, price = sum(parts), Price.from_cents(cents)
    e = exchange(book(yes=(), no=()))
    e.place(order(str(price), total, action=action, fees=MAKER_FEES), T0)
    taker = Side.NO if action is Action.BUY else Side.YES
    paid = Money(0)
    for part in parts:
        for report in e.on_trade(trade(str(price), str(part), taker=taker)):
            paid += report.fills[0].fee
    assert paid == MAKER_FEES.order_fee(price, total, action, maker=True)


@given(
    count=st.integers(1, 60),
    ahead=st.integers(1, 60),
    sizes=st.lists(st.decimals("0.01", "80", places=2), max_size=8),
)
def test_a_resting_order_never_fills_more_than_what_traded_past_the_queue(
    count: int, ahead: int, sizes: list[Decimal]
) -> None:
    e = exchange(book(yes=(("0.40", str(ahead)),)))
    e.place(order("0.40", count), T0)
    got = filled([r for s in sizes for r in e.on_trade(trade("0.40", str(s)))])
    assert got == float(min(count, max(sum(sizes) - ahead, 0)))


@given(
    count=st.integers(1, 100),
    limit=st.integers(1, 99),
    asks=st.dictionaries(st.integers(1, 99), st.integers(1, 50), max_size=6),
)
def test_taking_never_pays_over_the_limit_or_beyond_the_offer(
    count: int, limit: int, asks: dict[int, int]
) -> None:
    no = tuple((str(Price.from_cents(100 - c)), str(n)) for c, n in sorted(asks.items()))
    report = exchange(book(yes=(), no=no)).place(
        order(str(Price.from_cents(limit)), count, post_only=False), T0
    )
    assert all(f.price <= Price.from_cents(limit) and not f.fee.is_negative() for f in report.fills)
    offered = sum(n for c, n in asks.items() if c <= limit)
    assert filled([report]) == min(count, offered)
