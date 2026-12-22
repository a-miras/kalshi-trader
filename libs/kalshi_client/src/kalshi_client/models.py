"""Typed models for Kalshi API requests and responses.

Kalshi sends prices as fixed-point dollar strings (``"0.5600"``) and contract
counts as fixed-point strings (``"10.00"``; fractional contracts are allowed).
Prices become :class:`common.money.Price`, counts become exact ``Decimal``s, and
dollar amounts stay exact ``Decimal`` (portfolio fields can carry up to 6 places;
convert to :class:`common.money.Money` explicitly). Floats are never accepted.

Unlike our internal events, these models ignore unknown fields: Kalshi adds
fields often, and the client must keep working when it does.

Order direction: the V2 order endpoints quote everything on the YES leg
(``side: "bid"`` buys YES, ``"ask"`` sells YES). Buying NO at ``q`` is selling
YES at ``1 - q``. :func:`build_order_request` does that mapping.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Annotated, Any
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, PlainSerializer

from common.enums import Action, MarketStatus, Side
from common.money import Price

__all__ = [
    "Balance",
    "BookSide",
    "CancelOrderResponse",
    "ContractCount",
    "CreateOrderRequest",
    "CreateOrderResponse",
    "Dollars",
    "Event",
    "EventsPage",
    "ExchangeStatus",
    "Fill",
    "FillsPage",
    "KalshiOrderStatus",
    "Market",
    "MarketPosition",
    "MarketsPage",
    "Order",
    "OrderGroup",
    "OrderGroupCreated",
    "OrderGroupsPage",
    "OrderbookLevel",
    "OrdersPage",
    "PositionsPage",
    "RestOrderbook",
    "SelfTradePrevention",
    "Series",
    "Settlement",
    "SettlementsPage",
    "ShardBalance",
    "TimeInForce",
    "Trade",
    "TradesPage",
    "build_order_request",
    "format_count",
    "normalize_market_status",
]


def _exact_decimal(value: Any) -> Decimal:
    if isinstance(value, bool | float):
        raise ValueError(f"expected a decimal string, got {type(value).__name__}")
    if isinstance(value, Decimal | int):
        result = Decimal(value)
    elif isinstance(value, str):
        try:
            result = Decimal(value.strip())
        except InvalidOperation:
            raise ValueError(f"invalid decimal string {value!r}") from None
    else:
        raise ValueError(f"expected a decimal string, got {type(value).__name__}")
    if not result.is_finite():
        raise ValueError(f"decimal must be finite, got {value!r}")
    return result


def format_count(count: Decimal | int) -> str:
    """Kalshi's fixed-point count format: 2 decimal places, e.g. ``"1.00"``."""
    value = _exact_decimal(count)
    quantized = value.quantize(Decimal("0.01"))
    if quantized != value:
        raise ValueError(f"count {value} has more than 2 decimal places")
    if quantized <= 0:
        raise ValueError(f"count must be positive, got {value}")
    return format(quantized, "f")


ContractCount = Annotated[Decimal, BeforeValidator(_exact_decimal)]
"""A contract count such as ``"10.00"`` (fractional contracts allowed)."""

Dollars = Annotated[Decimal, BeforeValidator(_exact_decimal)]
"""An exact dollar amount as Kalshi sends it (may have more than 4 places)."""


class _KalshiModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


class _KalshiRecord(BaseModel):
    """A reference-data object whose unknown fields are kept, so the full API object
    can be stored as fetched (``raw`` columns) and new fields aren't lost."""

    model_config = ConfigDict(frozen=True, extra="allow")

    def raw(self) -> dict[str, Any]:
        """Every field, known or not, as JSON-ready values."""
        return self.model_dump(mode="json", exclude_none=False)


# --------------------------------------------------------------------- exchange and portfolio


class ExchangeStatus(_KalshiModel):
    exchange_active: bool
    trading_active: bool
    exchange_estimated_resume_time: str | None = None


class ShardBalance(_KalshiModel):
    exchange_index: int
    balance: Dollars


class Balance(_KalshiModel):
    balance: int
    """Available balance in cents (legacy integer field), summed over shards."""
    balance_dollars: Dollars | None = None
    portfolio_value: int | None = None
    balance_breakdown: tuple[ShardBalance, ...] = ()
    """Balance per exchange shard. An order can only use its market's shard balance."""

    def shard_balance(self, exchange_index: int) -> Decimal:
        """Dollars available on one exchange shard (0 if not listed)."""
        for shard in self.balance_breakdown:
            if shard.exchange_index == exchange_index:
                return shard.balance
        return Decimal(0)


# --------------------------------------------------------------------- markets


def normalize_market_status(status: str) -> MarketStatus:
    """Map Kalshi's market status values onto our :class:`MarketStatus`."""
    mapping = {
        "initialized": MarketStatus.UNOPENED,
        "unopened": MarketStatus.UNOPENED,
        "active": MarketStatus.OPEN,
        "open": MarketStatus.OPEN,
        "inactive": MarketStatus.PAUSED,
        "closed": MarketStatus.CLOSED,
        "determined": MarketStatus.DETERMINED,
        "disputed": MarketStatus.DETERMINED,
        "amended": MarketStatus.DETERMINED,
        "finalized": MarketStatus.SETTLED,
        "settled": MarketStatus.SETTLED,
    }
    try:
        return mapping[status]
    except KeyError:
        raise ValueError(f"unknown Kalshi market status {status!r}") from None


class Series(_KalshiRecord):
    """``GET /series/{series_ticker}`` → ``series``: a recurring market template."""

    ticker: str
    title: str
    category: str | None = None
    frequency: str | None = None


class Market(_KalshiRecord):
    ticker: str
    event_ticker: str
    status: str
    """Kalshi's raw status; see :meth:`normalized_status`."""
    title: str | None = None
    subtitle: str | None = None
    yes_sub_title: str | None = None
    open_time: AwareDatetime | None = None
    close_time: AwareDatetime | None = None
    yes_bid_dollars: Price | None = None
    yes_ask_dollars: Price | None = None
    no_bid_dollars: Price | None = None
    no_ask_dollars: Price | None = None
    last_price_dollars: Price | None = None
    result: str | None = None
    """``"yes"``, ``"no"`` or ``"scalar"`` once determined; empty before."""
    settlement_ts: AwareDatetime | None = None
    settlement_value_dollars: Dollars | None = None
    """What one YES contract paid. Between 0 and 1 for an unusual settlement."""
    rules_primary: str | None = None
    rules_secondary: str | None = None
    exchange_index: int = 0
    """Which exchange shard the market trades on; orders draw on that shard's balance."""

    def normalized_status(self) -> MarketStatus:
        return normalize_market_status(self.status)


class MarketsPage(_KalshiModel):
    markets: tuple[Market, ...] = ()
    cursor: str | None = None


class Event(_KalshiRecord):
    """``GET /events`` item: one instance of a series, often a set of brackets."""

    event_ticker: str
    series_ticker: str
    title: str
    sub_title: str | None = None
    category: str | None = None
    mutually_exclusive: bool = False
    strike_date: AwareDatetime | None = None
    markets: tuple[Market, ...] = ()
    """Present when requested with ``with_nested_markets=true``."""


class EventsPage(_KalshiModel):
    events: tuple[Event, ...] = ()
    cursor: str | None = None


class Trade(_KalshiModel):
    """``GET /markets/trades`` item: one trade on the public tape."""

    trade_id: str
    ticker: str
    count_fp: ContractCount
    yes_price_dollars: Price
    taker_outcome_side: Side | None = None
    taker_side: Side | None = None
    """Deprecated by Kalshi in favour of ``taker_outcome_side``; used as a fallback."""
    created_time: AwareDatetime

    def taker(self) -> Side:
        """The side the taker bought."""
        side = self.taker_outcome_side or self.taker_side
        if side is None:
            raise ValueError(f"trade {self.trade_id} has no taker side")
        return side


class TradesPage(_KalshiModel):
    trades: tuple[Trade, ...] = ()
    cursor: str | None = None


class OrderbookLevel(_KalshiModel):
    price: Price
    count: ContractCount


def _levels(value: Any) -> Any:
    # Kalshi sends levels as ["0.4200", "10.00"] pairs.
    if isinstance(value, list):
        return [
            {"price": item[0], "count": item[1]} if isinstance(item, list | tuple) else item
            for item in value
        ]
    return value


Levels = Annotated[tuple[OrderbookLevel, ...], BeforeValidator(_levels)]


class RestOrderbook(_KalshiModel):
    """``GET /markets/{ticker}/orderbook``: bids only, sorted ascending (best last)."""

    yes: Levels = Field(default=(), validation_alias="yes_dollars")
    no: Levels = Field(default=(), validation_alias="no_dollars")


# --------------------------------------------------------------------- orders


class BookSide(StrEnum):
    """The V2 order ``side``, always on the YES leg."""

    BID = "bid"  # buy YES (economically: sell NO)
    ASK = "ask"  # sell YES (economically: buy NO)


class TimeInForce(StrEnum):
    GOOD_TILL_CANCELED = "good_till_canceled"
    IMMEDIATE_OR_CANCEL = "immediate_or_cancel"
    FILL_OR_KILL = "fill_or_kill"


class SelfTradePrevention(StrEnum):
    TAKER_AT_CROSS = "taker_at_cross"
    MAKER = "maker"


class KalshiOrderStatus(StrEnum):
    RESTING = "resting"
    CANCELED = "canceled"
    EXECUTED = "executed"


_PriceStr = Annotated[Price, PlainSerializer(lambda p: p.to_kalshi(), return_type=str)]


class CreateOrderRequest(BaseModel):
    """Body for ``POST /portfolio/events/orders`` (V2)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ticker: str
    side: BookSide
    count: str
    price: _PriceStr
    time_in_force: TimeInForce
    self_trade_prevention_type: SelfTradePrevention = SelfTradePrevention.TAKER_AT_CROSS
    client_order_id: str
    post_only: bool = False
    reduce_only: bool = False
    cancel_order_on_pause: bool = False
    order_group_id: str | None = None
    subaccount: int = 0
    exchange_index: int | None = None
    """The market's exchange shard; omit to let Kalshi route it."""

    def to_body(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)


def build_order_request(
    *,
    ticker: str,
    side: Side,
    action: Action,
    price: Price,
    count: Decimal | int,
    client_order_id: UUID,
    time_in_force: TimeInForce = TimeInForce.GOOD_TILL_CANCELED,
    post_only: bool = False,
    order_group_id: str | None = None,
    exchange_index: int | None = None,
    reduce_only: bool = False,
) -> CreateOrderRequest:
    """Translate (side, action, price of that side) into a V2 YES-leg order.

    ``price`` is the price of the contract side being traded: buying NO at
    $0.30 is sent as an ask on YES at $0.70. Kalshi accepts ``reduce_only`` only
    with ``immediate_or_cancel``.
    """
    if price in (Price(0), Price(1)):
        raise ValueError("limit price must be strictly between 0 and 1")
    buys_yes_leg = (side is Side.YES) == (action is Action.BUY)
    yes_price = price if side is Side.YES else price.complement()
    return CreateOrderRequest(
        ticker=ticker,
        side=BookSide.BID if buys_yes_leg else BookSide.ASK,
        count=format_count(count),
        price=yes_price,
        time_in_force=time_in_force,
        client_order_id=str(client_order_id),
        post_only=post_only,
        order_group_id=order_group_id,
        exchange_index=exchange_index,
        reduce_only=reduce_only,
    )


class CreateOrderResponse(_KalshiModel):
    order_id: str
    client_order_id: str | None = None
    fill_count: ContractCount
    remaining_count: ContractCount
    ts_ms: int


class CancelOrderResponse(_KalshiModel):
    order_id: str
    client_order_id: str | None = None
    reduced_by: ContractCount
    ts_ms: int | None = None


class Order(_KalshiModel):
    """``GET /portfolio/orders/{order_id}`` → ``order``."""

    order_id: str
    client_order_id: str | None = None
    ticker: str
    status: KalshiOrderStatus
    outcome_side: Side
    book_side: BookSide
    yes_price_dollars: Price
    no_price_dollars: Price
    fill_count_fp: ContractCount
    remaining_count_fp: ContractCount
    initial_count_fp: ContractCount
    taker_fees_dollars: Dollars | None = None
    maker_fees_dollars: Dollars | None = None
    created_time: datetime | None = None


class OrdersPage(_KalshiModel):
    orders: tuple[Order, ...] = ()
    cursor: str | None = None


class Fill(_KalshiModel):
    """``GET /portfolio/fills`` item: one execution of one of our orders.

    ``book_side`` is ``bid`` for buying YES or selling NO, and ``ask`` for the reverse.
    """

    fill_id: str
    order_id: str
    ticker: str
    outcome_side: Side
    book_side: BookSide
    count_fp: ContractCount
    yes_price_dollars: Price
    is_taker: bool
    fee_cost: Dollars
    created_time: AwareDatetime | None = None


class FillsPage(_KalshiModel):
    fills: tuple[Fill, ...] = ()
    cursor: str | None = None


class MarketPosition(_KalshiModel):
    """``GET /portfolio/positions`` item: what the account holds in one market."""

    ticker: str
    position_fp: ContractCount
    """Above zero for YES contracts, below zero for NO."""
    fees_paid_dollars: Dollars
    realized_pnl_dollars: Dollars
    market_exposure_dollars: Dollars


class PositionsPage(_KalshiModel):
    market_positions: tuple[MarketPosition, ...] = ()
    cursor: str | None = None


class Settlement(_KalshiModel):
    """``GET /portfolio/settlements`` item: a market that paid out."""

    ticker: str
    market_result: str
    """``"yes"``, ``"no"`` or ``"scalar"``."""
    revenue: int
    """Payout in cents."""
    fee_cost: Dollars
    settled_time: AwareDatetime


class SettlementsPage(_KalshiModel):
    settlements: tuple[Settlement, ...] = ()
    cursor: str | None = None


class OrderGroupCreated(_KalshiModel):
    order_group_id: str


class OrderGroup(_KalshiModel):
    """``GET /portfolio/order_groups`` item. It only takes orders on its own shard."""

    id: str
    contracts_limit_fp: ContractCount | None = None
    exchange_index: int = 0


class OrderGroupsPage(_KalshiModel):
    order_groups: tuple[OrderGroup, ...] = ()
