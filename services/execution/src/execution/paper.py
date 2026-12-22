"""Paper fill simulator: fills against the live order book and public trades.

Pure: no I/O and no clock, so the backtester can use it too. It errs on the
strict side, because paper results that flatter the strategy are worthless.

**An order that takes** fills only against contracts on offer in the book, level
by level, at those prices. What it takes stays taken: the real book doesn't know
about us, so the same contracts can't be bought twice. The rest is canceled.

**A resting order** joins the back of the queue at its price. Only public trades
move it forward:

* a trade at our price first uses up the contracts that were ahead of us, and
  only the excess fills us;
* a trade at a worse price for the taker than ours would have reached us first,
  so it fills us;
* contracts ahead of us that are canceled are *not* counted, because they can't
  be told apart from trades that haven't arrived yet.

Kalshi's book holds bids only, so every order is seen as a bid or as hitting one:
buying YES at 40c rests as a YES bid at 40c, or hits NO bids at 60c and up.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from common.enums import Action, OrderStatus, Side
from common.events import Book, PriceLevel, PublicTrade
from common.fees import Fees
from common.money import Count, Money, Price
from execution.orders import NewFill, Order, Report

__all__ = ["PaperExchange", "PaperVenue"]

_ZERO = Decimal(0)
_ONE = Decimal(1)
RESTARTED = "the paper simulator restarted"


@dataclass(slots=True)
class _Resting:
    order: Order
    bid_side: Side
    bid_price: Price
    ahead: Decimal
    """Contracts in front of us in the queue."""
    remaining: Decimal
    since: datetime
    bill: _Bill


@dataclass(slots=True)
class _Bill:
    """Fees over an order's fills. Kalshi rounds the order's cash total to a cent and
    carries the rounding from fill to fill."""

    fees: Fees
    action: Action
    is_taker: bool
    cash: Decimal = _ZERO
    raw: Decimal = _ZERO
    charged: Decimal = _ZERO

    def add(self, price: Price, count: Decimal) -> Money:
        rate = self.fees.taker if self.is_taker else self.fees.maker
        cash = price.dollars * count
        self.cash += cash
        self.raw += rate * cash * (_ONE - price.dollars)
        if self.action is Action.BUY:
            due = Money.ceil_to_cent(self.cash + self.raw).amount - self.cash
        else:
            due = self.cash - Money.floor_to_cent(self.cash - self.raw).amount
        fee = Money.quantize(max(due - self.charged, _ZERO))
        self.charged += fee.amount
        return fee


class PaperExchange:
    """Holds the newest books and our simulated resting orders."""

    def __init__(self, max_book_age: timedelta) -> None:
        self._max_book_age = max_book_age
        self._books: dict[str, Book] = {}
        self._taken: dict[tuple[str, Side, Price], Decimal] = {}
        self._resting: dict[UUID, _Resting] = {}

    def __contains__(self, client_order_id: UUID) -> bool:
        return client_order_id in self._resting

    def resting(self) -> list[UUID]:
        return list(self._resting)

    # ----------------------------------------------------------------- market data

    def on_book(self, book: Book) -> None:
        """Keep the newest book, and forget what we took from levels that are gone."""
        ticker = book.market_ticker
        last = self._books.get(ticker)
        if last is not None and book.received_ts < last.received_ts:
            return
        self._books[ticker] = book
        shown = {(ticker, s, x.price): x.count.value for s in Side for x in _bids(book, s)}
        for key in [k for k in self._taken if k[0] == ticker]:
            left = min(self._taken[key], shown.get(key, _ZERO))
            if left > _ZERO:
                self._taken[key] = left
            else:
                del self._taken[key]

    def on_trade(self, trade: PublicTrade) -> list[Report]:
        """Fill the resting orders that this trade would have reached, best price first."""
        # The taker bought one side by hitting bids for the other.
        side = _other(trade.taker_side)
        price = trade.yes_price if side is Side.YES else trade.yes_price.complement()
        volume = trade.count.value
        reached = [
            r
            for r in self._resting.values()
            if r.order.market_ticker == trade.market_ticker
            and r.bid_side is side
            and r.bid_price >= price
            and trade.exchange_ts > r.since
        ]
        reports = []
        for r in sorted(reached, key=lambda r: (-r.bid_price.dollars, r.since)):
            available = volume
            if r.bid_price == price:
                passed = min(r.ahead, volume)
                r.ahead -= passed
                available -= passed
            size = min(available, r.remaining)
            if size <= _ZERO:
                continue
            volume -= size
            reports.append(self._fill_resting(r, size, trade))
        return reports

    def _fill_resting(self, r: _Resting, size: Decimal, trade: PublicTrade) -> Report:
        order = r.order
        r.remaining -= size
        done = r.remaining == _ZERO
        if done:
            del self._resting[order.client_order_id]
        fill = NewFill(
            # The trade id makes it unique, and the same if the trade is seen again.
            fill_id=f"paper-{order.client_order_id}-{trade.trade_id}",
            price=order.limit_price,
            count=Count(size),
            fee=r.bill.add(order.limit_price, size),
            is_taker=False,
            ts=trade.exchange_ts,
        )
        return Report(
            order.client_order_id,
            OrderStatus.EXECUTED if done else OrderStatus.RESTING,
            exchange_order_id=_exchange_id(order),
            fills=(fill,),
            ts=trade.exchange_ts,
        )

    # ----------------------------------------------------------------- orders

    def place(self, order: Order, now: datetime) -> Report:
        """Accept, fill or refuse a new order."""
        book = self._books.get(order.market_ticker)
        if book is None or book.age(now) >= self._max_book_age:
            return self._refuse(order, "no fresh order book", now)
        if order.fees is None:
            return self._refuse(order, "the market's fee type isn't supported", now)
        bid_side, bid_price = _as_bid(order)
        # Bids on the other side at or above the complement of ours are what we'd hit.
        hits = [x for x in _bids(book, _other(bid_side)) if x.price >= bid_price.complement()]
        if order.post_only:
            if hits:
                return self._refuse(order, "post only cross", now)
            ahead = next((x.count.value for x in _bids(book, bid_side) if x.price == bid_price), 0)
            self._resting[order.client_order_id] = _Resting(
                order=order,
                bid_side=bid_side,
                bid_price=bid_price,
                ahead=Decimal(ahead),
                remaining=order.remaining,
                since=now,
                bill=_Bill(order.fees, order.action, is_taker=False),
            )
            return self._report(order, OrderStatus.RESTING, now)
        return self._take(order, _other(bid_side), hits, order.fees, now)

    def _take(
        self, order: Order, hit_side: Side, hits: list[PriceLevel], fees: Fees, now: datetime
    ) -> Report:
        bill = _Bill(fees, order.action, is_taker=True)
        left = order.remaining
        fills: list[NewFill] = []
        for level in hits:
            key = (order.market_ticker, hit_side, level.price)
            size = min(left, level.count.value - self._taken.get(key, _ZERO))
            if size <= _ZERO:
                continue
            self._taken[key] = self._taken.get(key, _ZERO) + size
            left -= size
            # Buying pays the complement of the bid it hits; selling gets the bid.
            price = level.price if order.action is Action.SELL else level.price.complement()
            fills.append(
                NewFill(
                    fill_id=f"paper-{order.client_order_id}-take-{len(fills) + 1}",
                    price=price,
                    count=Count(size),
                    fee=bill.add(price, size),
                    is_taker=True,
                    ts=now,
                )
            )
        status = OrderStatus.EXECUTED if left == _ZERO else OrderStatus.CANCELED
        reason = None if left == _ZERO else "not enough contracts on offer at the limit price"
        return Report(
            order.client_order_id,
            status,
            exchange_order_id=_exchange_id(order),
            fills=tuple(fills),
            reason=reason,
            ts=now,
        )

    def cancel(self, order: Order, reason: str, now: datetime) -> Report:
        """Take the order off the simulated book. Works for one we don't know, too."""
        self._resting.pop(order.client_order_id, None)
        return self._report(order, OrderStatus.CANCELED, now, reason)

    def _refuse(self, order: Order, reason: str, now: datetime) -> Report:
        return Report(order.client_order_id, OrderStatus.REJECTED, reason=reason, ts=now)

    def _report(
        self, order: Order, status: OrderStatus, now: datetime, reason: str | None = None
    ) -> Report:
        return Report(
            order.client_order_id,
            status,
            exchange_order_id=_exchange_id(order),
            reason=reason,
            ts=now,
        )


def _exchange_id(order: Order) -> str:
    return f"paper-{order.client_order_id}"


def _other(side: Side) -> Side:
    return Side.NO if side is Side.YES else Side.YES


def _bids(book: Book, side: Side) -> tuple[PriceLevel, ...]:
    return book.yes_bids if side is Side.YES else book.no_bids


def _as_bid(order: Order) -> tuple[Side, Price]:
    """The bid an order rests as: selling YES at 60c is bidding 40c for NO."""
    if order.action is Action.BUY:
        return order.side, order.limit_price
    return _other(order.side), order.limit_price.complement()


class PaperVenue:
    """The simulator behind the :class:`execution.orders.Venue` interface."""

    def __init__(self, exchange: PaperExchange, clock: Callable[[], datetime]) -> None:
        self.exchange = exchange
        self._clock = clock

    async def place(self, order: Order) -> Report:
        return self.exchange.place(order, self._clock())

    async def sync(self, order: Order) -> Report | None:
        """Our place in the queue is kept in memory only, so a restart loses the order."""
        if order.client_order_id in self.exchange:
            return Report(
                order.client_order_id, OrderStatus.RESTING, exchange_order_id=_exchange_id(order)
            )
        return self.exchange.cancel(order, RESTARTED, self._clock())

    async def cancel(self, order: Order, reason: str) -> Report | None:
        return self.exchange.cancel(order, reason, self._clock())

    async def cancel_everything(self) -> int:
        return 0  # every simulated order is one of ours, and those are canceled one by one

    async def resting_ids(self) -> list[UUID]:
        return []

    def held(self) -> list[UUID]:
        return self.exchange.resting()

    async def trading_resumed(self) -> None:
        return None
