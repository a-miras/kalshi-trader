"""The fair-value strategy: trade when the price is wrong by more than the fee.

A contract's worth is a blend of the model's probability and the market's own
price (the middle of the best bid and ask). ``model_weight`` is the model's
share. Published tests found that weather forecasts traded at face value lose to
Kalshi's prices, so a disagreement is partly read as the model being wrong
(ADR 0007).

For each side:

1. **Take**, only if ``allow_take``: buy at the current ask if the edge after
   fees is at least ``take_edge``.
2. **Make**: rest a bid, one cent above the best bid or level with it, if that
   leaves at least ``min_edge``.
3. **Exit**: sell contracts already held when the bid pays at least ``exit_edge``
   more, after fees, than they are worth.
4. **Skip**: otherwise, and say why.

Buys priced under ``low_price_threshold`` need ``low_price_extra_margin`` more.
While it holds one side it never buys the other: that would add exposure
instead of closing the position.

Pure: no I/O and no clock. The time is the book's ``received_ts``. The size is
the most ``max_order_cost`` can buy; the risk engine cuts it to the Kelly size.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from uuid import UUID, uuid4

from common.config import RiskLimits
from common.enums import Action, DecisionOutcome, Side
from common.events import Book, Decision, Intent, Position, Prediction, PriceLevel
from common.money import Count, Money, Price
from strategy.fees import Fees

__all__ = ["FairValueParams", "FairValueStrategy"]

_CENT = Decimal("0.01")
_ONE = Decimal(1)


@dataclass(frozen=True, slots=True)
class FairValueParams:
    """Every number the strategy uses. Edges are dollars per contract after fees."""

    take_edge: Money
    min_edge: Money
    exit_edge: Money
    low_price_threshold: Price
    low_price_extra_margin: Money
    max_order_cost: Money
    """Most one buy may cost, fee included."""
    model_weight: Decimal = Decimal("0.5")
    """The model's share of a contract's worth, over 0 up to 1. The rest is the
    market's price."""
    allow_take: bool = False
    """Whether it may buy at once, or only rest bids."""
    max_spread: Decimal = Decimal("0.10")
    """With a wider gap between bid and ask, the market's price means too little."""

    def __post_init__(self) -> None:
        if self.take_edge < self.min_edge:
            raise ValueError("take_edge must be at least min_edge")
        if self.exit_edge.is_negative():
            raise ValueError("exit_edge must not be negative")
        if not 0 < self.model_weight <= 1:
            raise ValueError("model_weight must be over 0 and at most 1")

    @classmethod
    def from_limits(
        cls,
        limits: RiskLimits,
        *,
        take_edge: Money,
        exit_edge: Money,
        model_weight: Decimal = Decimal("0.5"),
        allow_take: bool = False,
    ) -> FairValueParams:
        """Use the risk engine's own margins, so it isn't sent trades it must refuse."""
        return cls(
            take_edge=take_edge,
            min_edge=limits.min_edge,
            exit_edge=exit_edge,
            low_price_threshold=limits.low_price_threshold,
            low_price_extra_margin=limits.low_price_extra_margin,
            max_order_cost=limits.max_order_cost,
            model_weight=model_weight,
            allow_take=allow_take,
        )


@dataclass(frozen=True, slots=True)
class _Offer:
    """One order the strategy could send, and what it would earn."""

    side: Side
    action: Action
    price: Price
    count: int
    post_only: bool
    fee: Money
    """For the whole order."""
    edge: Money
    """Per contract after fees, rounded down."""
    needed: Money

    @property
    def good(self) -> bool:
        return self.edge >= self.needed

    @property
    def fee_each(self) -> Money:
        return Money.quantize(self.fee.amount / self.count, ROUND_CEILING)

    def __str__(self) -> str:
        verb = (
            "selling" if self.action is Action.SELL else "bidding" if self.post_only else "buying"
        )
        return (
            f"{verb} {self.side.value.upper()} at {_usd(self.price.dollars)} leaves"
            f" {_usd(self.edge.amount)} after fees, needs {_usd(self.needed.amount)}"
        )


class FairValueStrategy:
    """Implements :class:`common.protocols.Strategy`.

    ``fees`` maps a market ticker to its fees. The caller keeps it current; a
    market missing from it is skipped.
    """

    name = "fair_value"

    def __init__(
        self,
        fees: Mapping[str, Fees],
        params: FairValueParams,
        new_id: Callable[[], UUID] = uuid4,
    ) -> None:
        self._fees = fees
        self._params = params
        self._new_id = new_id
        self._latest: dict[str, Prediction] = {}

    def on_prediction(self, p: Prediction, book: Book, pos: Position) -> list[Intent | Decision]:
        """Remember ``p`` for this market and act on it, unless a newer one is known."""
        known = self._latest.get(p.market_ticker)
        if known is not None and known.as_of > p.as_of:
            return []
        self._latest[p.market_ticker] = p
        return self._decide(p, book, pos)

    def on_book(self, book: Book, pos: Position) -> list[Intent | Decision]:
        """Look again at the latest prediction. Nothing to say without one."""
        p = self._latest.get(book.market_ticker)
        return [] if p is None else self._decide(p, book, pos)

    # ----------------------------------------------------------------- the rules

    def _decide(self, p: Prediction, book: Book, pos: Position) -> list[Intent | Decision]:
        if not (p.market_ticker == book.market_ticker == pos.market_ticker):
            raise ValueError("prediction, book and position are for different markets")
        if book.received_ts >= p.expires_at:
            return [self._skip(p, "prediction_expired: waiting for a new one")]
        fees = self._fees.get(p.market_ticker)
        if fees is None:
            return [self._skip(p, "fees_unknown: this market's fees are not supported")]
        bid, no_bid = book.best_yes_bid(), book.best_no_bid()
        if bid is None or no_bid is None:
            return [self._skip(p, "no_price: the order book needs both buyers and sellers")]
        ask = no_bid.complement()
        if ask.dollars - bid.dollars > self._params.max_spread:
            return [self._skip(p, f"wide_spread: bid {_usd(bid.dollars)}, ask {_usd(ask.dollars)}")]
        weight = self._params.model_weight
        middle = (bid.dollars + ask.dollars) / 2
        yes = weight * p.probability.value + (_ONE - weight) * middle

        held = None
        if not pos.position.is_zero():
            held = Side.YES if pos.position.is_positive() else Side.NO
            offer = self._exit(yes, book, held, abs(pos.position), fees)
            if offer is not None and offer.good:
                return self._trade(p, offer)

        sides = [held] if held else [Side.YES, Side.NO]
        takes = []
        if self._params.allow_take:
            takes = [o for s in sides if (o := self._take(yes, book, s, fees)) is not None]
        makes = [o for s in sides if (o := self._make(yes, book, s, fees)) is not None]
        for offers in (takes, makes):
            best = max((o for o in offers if o.good), key=lambda o: o.edge, default=None)
            if best is not None:
                return self._trade(p, best)
        if not takes and not makes:
            return [self._skip(p, "no_size: not even one contract can be bought")]
        closest = max(takes + makes, key=lambda o: o.edge.amount - o.needed.amount)
        return [self._skip(p, f"edge_too_small: {closest}", closest)]

    def _take(self, yes: Decimal, book: Book, side: Side, fees: Fees) -> _Offer | None:
        level = _best(book, _other(side))
        if level is None:
            return None
        return self._buy(yes, side, level.price.complement(), fees, depth=level.count.floor())

    def _make(self, yes: Decimal, book: Book, side: Side, fees: Fees) -> _Offer | None:
        """The highest whole-cent bid that is good, else the lowest one tried.

        It is never under the best bid, where it would only fill once the price
        had moved against it.
        """
        bid, other = _best(book, side), _best(book, _other(side))
        if bid is None or other is None:
            return None
        ask = other.price.complement().dollars
        outbid = bid.price.dollars.quantize(_CENT, ROUND_FLOOR) + _CENT
        under_ask = ask.quantize(_CENT, ROUND_CEILING) - _CENT
        price = min(outbid, under_ask)
        offer = None
        while price >= bid.price.dollars and price > 0:
            offer = self._buy(yes, side, Price(price), fees, depth=None)
            if offer is None or offer.good:
                break
            price -= _CENT
        return offer

    def _buy(
        self, yes: Decimal, side: Side, price: Price, fees: Fees, *, depth: int | None
    ) -> _Offer | None:
        """Buy as much as the budget allows; ``depth`` caps it (None: a resting bid)."""
        maker = depth is None
        budget = self._params.max_order_cost.amount

        def total(count: int) -> Decimal:
            fee = fees.order_fee(price, count, Action.BUY, maker=maker)
            return price.dollars * count + fee.amount

        count = int(budget / price.dollars)
        if depth is not None:
            count = min(count, depth)
        while count > 0 and total(count) > budget:
            count -= 1
        if count < 1:
            return None
        needed = self._params.min_edge if maker else self._params.take_edge
        if price < self._params.low_price_threshold:
            needed = needed + self._params.low_price_extra_margin
        return _Offer(
            side=side,
            action=Action.BUY,
            price=price,
            count=count,
            post_only=maker,
            fee=fees.order_fee(price, count, Action.BUY, maker=maker),
            edge=Money.quantize(_worth(yes, side) - total(count) / count, ROUND_FLOOR),
            needed=needed,
        )

    def _exit(self, yes: Decimal, book: Book, side: Side, held: Count, fees: Fees) -> _Offer | None:
        level = _best(book, side)
        if level is None:
            return None
        count = min(held.floor(), level.count.floor())
        if count < 1:
            return None
        fee = fees.order_fee(level.price, count, Action.SELL, maker=False)
        gain = level.price.dollars - fee.amount / count - _worth(yes, side)
        return _Offer(
            side=side,
            action=Action.SELL,
            price=level.price,
            count=count,
            post_only=False,
            fee=fee,
            edge=Money.quantize(gain, ROUND_FLOOR),
            needed=self._params.exit_edge,
        )

    # ----------------------------------------------------------------- output

    def _trade(self, p: Prediction, offer: _Offer) -> list[Intent | Decision]:
        kind = "exit" if offer.action is Action.SELL else "make" if offer.post_only else "take"
        reason = f"{kind}: {offer}"
        intent = Intent(
            intent_id=self._new_id(),
            strategy=self.name,
            market_ticker=p.market_ticker,
            side=offer.side,
            action=offer.action,
            limit_price=offer.price,
            count=Count(offer.count),
            post_only=offer.post_only,
            prediction_id=p.prediction_id,
            model_probability=p.probability,
            expected_edge=offer.edge,
            reason=reason,
        )
        decision = Decision(
            decision_id=self._new_id(),
            strategy=self.name,
            market_ticker=p.market_ticker,
            outcome=DecisionOutcome.TRADE,
            reason=reason,
            prediction_id=p.prediction_id,
            model_probability=p.probability,
            price=offer.price,
            fee=offer.fee_each,
            edge=offer.edge,
            intent_id=intent.intent_id,
        )
        return [intent, decision]

    def _skip(self, p: Prediction, reason: str, offer: _Offer | None = None) -> Decision:
        return Decision(
            decision_id=self._new_id(),
            strategy=self.name,
            market_ticker=p.market_ticker,
            outcome=DecisionOutcome.SKIP,
            reason=reason,
            prediction_id=p.prediction_id,
            model_probability=p.probability,
            price=offer.price if offer else None,
            fee=offer.fee_each if offer else None,
            edge=offer.edge if offer else None,
        )


def _other(side: Side) -> Side:
    return Side.NO if side is Side.YES else Side.YES


def _best(book: Book, side: Side) -> PriceLevel | None:
    bids = book.yes_bids if side is Side.YES else book.no_bids
    return bids[0] if bids else None


def _worth(yes: Decimal, side: Side) -> Decimal:
    """What one contract of ``side`` is worth, from the worth of YES."""
    return yes if side is Side.YES else _ONE - yes


def _usd(value: Decimal) -> str:
    """Dollars with at least 2 decimals: ``0.45``, ``0.0312``."""
    text = f"{value:.4f}"
    return text[:-2] if text.endswith("00") else text
