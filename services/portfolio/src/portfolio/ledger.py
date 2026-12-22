"""Profit and loss from fills and market results. Pure: no I/O and no clock.

Everything is worked out again from all fills each time, so a restart, a repeated
event or a fill that arrives late can't leave a wrong number behind.

**One signed number per market.** YES contracts count up and NO contracts count down,
as on Kalshi: buying NO is the same trade as selling YES at $1 minus the price. A
trade first closes what is held on the other side, then opens the rest.

**Average cost.** Selling part of a position takes out its share of the cost.

**Fees are separate.** ``realized`` and ``unrealized`` are before fees, so for the
whole account::

    equity = starting cash + realized + unrealized - fees
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from common.enums import Action, Side
from common.money import Count, Money, Price

__all__ = ["Holding", "MarketLedger", "Result", "Totals", "Trade", "build", "totals"]

_ZERO = Decimal(0)
_ONE = Decimal(1)
_COST_QUANTUM = Decimal("0.000001")
"""Exact for any price times any count. Only a partial close can need rounding."""
_SMALLEST = Money("0.0001")


@dataclass(frozen=True, slots=True)
class Trade:
    """One fill, seen from the YES side."""

    trade_id: str
    market: str
    change: Decimal
    """Contracts: above zero for buying YES or selling NO, else below zero."""
    yes_price: Decimal
    fee: Decimal
    ts: datetime

    @classmethod
    def of(
        cls,
        trade_id: str,
        market: str,
        side: Side,
        action: Action,
        price: Price,
        count: Count,
        fee: Money,
        ts: datetime,
    ) -> Trade:
        up = (side is Side.YES) == (action is Action.BUY)
        yes = price if side is Side.YES else price.complement()
        return cls(
            trade_id, market, count.value if up else -count.value, yes.dollars, fee.amount, ts
        )


@dataclass(frozen=True, slots=True)
class Result:
    """How a market ended. Each winning contract pays $1."""

    side: Side
    settled_at: datetime


@dataclass(frozen=True, slots=True)
class Holding:
    """What was held when a market settled."""

    yes: Count
    no: Count
    payout: Money


@dataclass(slots=True)
class MarketLedger:
    """Running figures for one market."""

    market: str
    net: Decimal = _ZERO
    cost: Decimal = _ZERO
    realized: Decimal = _ZERO
    fees: Decimal = _ZERO
    trades: int = 0
    last_trade: datetime | None = None
    settled: Holding | None = None

    @property
    def side(self) -> Side | None:
        if self.net == 0:
            return None
        return Side.YES if self.net > 0 else Side.NO

    def trade(self, t: Trade) -> None:
        held = abs(self.net)
        size = abs(t.change)
        closing = min(held, size) if self.net * t.change < 0 else _ZERO
        if closing:
            # What the held side sells for: a NO contract is worth $1 minus the YES price.
            price = t.yes_price if self.net > 0 else _ONE - t.yes_price
            self._close(closing, price * closing)
        opening = size - closing
        self.cost += opening * (t.yes_price if t.change > 0 else _ONE - t.yes_price)
        self.net += t.change
        self.fees += t.fee
        self.trades += 1
        if self.last_trade is None or t.ts > self.last_trade:
            self.last_trade = t.ts

    def settle(self, result: Result) -> None:
        held = abs(self.net)
        payout = held if self.side is result.side else _ZERO
        self.settled = Holding(
            yes=Count(max(self.net, _ZERO)),
            no=Count(max(-self.net, _ZERO)),
            payout=Money.quantize(payout),
        )
        self._close(held, payout)
        self.net = _ZERO

    def _close(self, count: Decimal, proceeds: Decimal) -> None:
        held = abs(self.net)
        cost = self.cost if count == held else self.cost * count / held
        cost = cost.quantize(_COST_QUANTUM)
        self.cost -= cost
        self.realized += proceeds - cost

    def value(self, mark: Decimal) -> Decimal:
        """What the open contracts are worth at ``mark`` dollars each."""
        return abs(self.net) * mark

    # ----------------------------------------------------------------- stored form

    @property
    def position(self) -> Count:
        return Count(self.net)

    @property
    def average_price(self) -> Price | None:
        if self.net == 0:
            return None
        return Price(Money.quantize(self.cost / abs(self.net)).amount)

    @property
    def cost_basis(self) -> Money:
        cost = Money.quantize(self.cost)
        # The risk engine refuses an open position that seems to have cost nothing.
        return _SMALLEST if self.net != 0 and cost.is_zero() else cost


@dataclass(frozen=True, slots=True)
class Totals:
    """The whole account, before the starting cash is added."""

    realized: Money
    unrealized: Money
    fees: Money
    trades: int

    @property
    def change(self) -> Money:
        """How far equity has moved from the starting cash."""
        return self.realized + self.unrealized - self.fees


def build(trades: Iterable[Trade], results: Mapping[str, Result]) -> dict[str, MarketLedger]:
    """Replay every trade in time order, then settle the markets that have a result."""
    ledgers: dict[str, MarketLedger] = {}
    for t in sorted(trades, key=lambda t: (t.ts, t.trade_id)):
        ledgers.setdefault(t.market, MarketLedger(t.market)).trade(t)
    for market, result in results.items():
        if market in ledgers:
            ledgers[market].settle(result)
    return ledgers


def totals(ledgers: Mapping[str, MarketLedger], marks: Mapping[str, Decimal]) -> Totals:
    """Account totals with open contracts valued at ``marks``: dollars per contract of
    the side held. A market without a mark counts at what it cost."""
    unrealized = _ZERO
    for market, ledger in ledgers.items():
        if market in marks:
            unrealized += ledger.value(marks[market]) - ledger.cost
    return Totals(
        realized=Money.quantize(sum((x.realized for x in ledgers.values()), _ZERO)),
        unrealized=Money.quantize(unrealized),
        fees=Money.quantize(sum((x.fees for x in ledgers.values()), _ZERO)),
        trades=sum(x.trades for x in ledgers.values()),
    )
