"""Compare two sets of records that should agree. Pure: no I/O and no clock.

Each function returns :class:`Problem` objects, one per disagreement and none when
all is well. The same functions serve the running service and ``demo-check``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from common.enums import Side
from common.money import Money
from kalshi_client.models import BookSide, Fill, MarketPosition, Settlement
from portfolio.ledger import MarketLedger, Result, Trade

__all__ = [
    "OrderFills",
    "Problem",
    "check_fills",
    "check_orders",
    "check_positions",
    "check_settlements",
    "check_totals",
    "trade_from_kalshi",
]

_CENT = Decimal("0.01")
_ONE = Decimal(1)
_ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class Problem:
    key: str
    """The same disagreement has the same key on every check."""
    text: str


@dataclass(frozen=True, slots=True)
class OrderFills:
    """An order's own filled count, and what its saved fills add up to."""

    order_id: str
    filled: Decimal
    saved: Decimal


def trade_from_kalshi(fill: Fill) -> Trade:
    if fill.created_time is None:
        raise ValueError(f"fill {fill.fill_id} has no time")
    return Trade(
        trade_id=fill.fill_id,
        market=fill.ticker,
        change=fill.count_fp if fill.book_side is BookSide.BID else -fill.count_fp,
        yes_price=fill.yes_price_dollars.dollars,
        fee=Money.quantize(fill.fee_cost).amount,
        ts=fill.created_time,
    )


# --------------------------------------------------------------------- our own records


def check_orders(orders: Iterable[OrderFills]) -> list[Problem]:
    """Every order's filled count equals the sum of its fills."""
    return [
        Problem(f"order:{o.order_id}", f"order {o.order_id} says {o.filled} filled, not {o.saved}")
        for o in orders
        if o.filled != o.saved
    ]


def check_totals(
    trades: Iterable[Trade],
    results: Mapping[str, Result],
    ledgers: Mapping[str, MarketLedger],
    marks: Mapping[str, Decimal],
) -> list[Problem]:
    """Profit worked out a second way: money in and out, plus what is left.

    Seen from the YES side, every trade moves ``-change x price`` of cash, and what is
    left is worth ``net x YES value``, where a NO contract is minus one YES. No average
    cost is involved, so a mistake in the ledger's bookkeeping shows up here.
    """
    cash: dict[str, Decimal] = {}
    net: dict[str, Decimal] = {}
    for t in trades:
        cash[t.market] = cash.get(t.market, _ZERO) - t.change * t.yes_price
        net[t.market] = net.get(t.market, _ZERO) + t.change
    problems = []
    for market in sorted(cash.keys() | ledgers.keys()):
        left = net.get(market, _ZERO)
        ledger = ledgers.get(market) or MarketLedger(market)
        profit, expected = ledger.realized, cash.get(market, _ZERO)
        if market in results:
            expected += left if results[market].side is Side.YES else _ZERO
            left = _ZERO
        elif left:
            # Without a price, the ledger counts it at cost: any price will do here.
            mark = marks.get(market, _ZERO)
            expected += left * (mark if left > 0 else _ONE - mark)
            profit += ledger.value(mark) - ledger.cost
        if ledger.net != left or profit != expected:
            problems.append(
                Problem(
                    f"totals:{market}",
                    f"{market}: ledger has {ledger.net} contracts and ${profit} profit, "
                    f"its trades add up to {left} and ${expected}",
                )
            )
    return problems


# --------------------------------------------------------------------- against Kalshi


def check_fills(
    ours: Mapping[str, Trade],
    our_orders: Iterable[str],
    theirs: Iterable[Fill],
    since: datetime,
) -> list[Problem]:
    """Our fills since ``since`` equal Kalshi's, to the last digit. ``ours`` holds all of
    ours; Kalshi fills of orders that aren't ours are left out."""
    known = set(our_orders)
    kalshi = {f.fill_id: trade_from_kalshi(f) for f in theirs if f.order_id in known}
    problems = []
    for fill_id, trade in kalshi.items():
        mine = ours.get(fill_id)
        if mine is None:
            text = f"{trade.market}: we have no record of Kalshi fill {fill_id}"
        elif _facts(mine) != _facts(trade):
            text = f"{trade.market}: fill {fill_id} differs from Kalshi's"
        else:
            continue
        problems.append(Problem(f"fill:{fill_id}", text))
    for fill_id, trade in ours.items():
        if trade.ts >= since and fill_id not in kalshi:
            text = f"{trade.market}: Kalshi doesn't list our fill {fill_id}"
            problems.append(Problem(f"fill:{fill_id}", text))
    return problems


def _facts(t: Trade) -> tuple[str, Decimal, Decimal, Decimal]:
    return t.market, t.change, t.yes_price, t.fee


def check_positions(
    ledgers: Mapping[str, MarketLedger], theirs: Iterable[MarketPosition]
) -> list[Problem]:
    """Contracts and fees in every market we traded that hasn't settled."""
    kalshi = {p.ticker: p for p in theirs}
    problems = []
    for market, ledger in ledgers.items():
        if ledger.settled is not None:
            continue
        position = kalshi.get(market)
        held = position.position_fp if position is not None else _ZERO
        if held != ledger.net:
            text = f"{market}: we hold {ledger.net} contracts, Kalshi says {held}"
            problems.append(Problem(f"position:{market}", text))
        elif position is not None and _differ(position.fees_paid_dollars, ledger.fees):
            text = (
                f"{market}: we paid ${ledger.fees} fees, Kalshi says ${position.fees_paid_dollars}"
            )
            problems.append(Problem(f"fees:{market}", text))
    return problems


def check_settlements(
    ledgers: Mapping[str, MarketLedger],
    results: Mapping[str, Result],
    theirs: Iterable[Settlement],
    since: datetime,
) -> list[Problem]:
    """Result, payout and fees of every market that settled since ``since``."""
    kalshi = {s.ticker: s for s in theirs}
    problems = []
    for market, result in results.items():
        holding = ledgers[market].settled if market in ledgers else None
        if holding is None:
            continue
        settlement = kalshi.get(market)
        if settlement is None:
            if result.settled_at < since or (holding.yes.is_zero() and holding.no.is_zero()):
                continue
            text = "Kalshi doesn't list a payout"
        elif settlement.market_result != result.side.value:
            text = f"we settled it as {result.side.value}, Kalshi as {settlement.market_result}"
        elif _differ(settlement.revenue * _CENT, holding.payout.amount):
            text = f"we booked a ${holding.payout} payout, Kalshi paid {settlement.revenue} cents"
        elif _differ(settlement.fee_cost, ledgers[market].fees):
            text = f"we paid ${ledgers[market].fees} fees, Kalshi says ${settlement.fee_cost}"
        else:
            continue
        problems.append(Problem(f"settlement:{market}", f"{market}: {text}"))
    return problems


def _differ(a: Decimal, b: Decimal) -> bool:
    """Whether two amounts differ by a cent or more. Kalshi rounds some to a cent."""
    return abs(a - b) >= _CENT
