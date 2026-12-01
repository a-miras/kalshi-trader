"""Event envelope and payload schemas for the Redis Streams event bus.

Every message on the bus is an :class:`Envelope` (README, "Contracts between
services") whose ``payload`` is one of the payload models below. ``EVENT_SPECS``
maps each event ``type`` to its stream and payload model.

All payloads are immutable, reject unknown fields, and require timezone-aware
timestamps (normalized to UTC), so backtests stay point-in-time correct.
Money, prices and probabilities use the exact types from :mod:`common.money`
and are strings in JSON.

These models are shared contracts. Changing them needs an ADR in ``docs/adr/``
and a re-export of ``docs/events/`` (``make schemas``).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Annotated, Any, ClassVar, Literal, cast
from uuid import UUID, uuid4

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    NonNegativeInt,
    StringConstraints,
    model_validator,
)

from common.enums import (
    Action,
    AlertSeverity,
    DecisionOutcome,
    MarketStatus,
    Mode,
    OrderStatus,
    Side,
    Source,
    Stream,
)
from common.money import Count, Money, Price, Probability

__all__ = [
    "EVENT_SPECS",
    "Alert",
    "Book",
    "Decision",
    "Envelope",
    "EventSpec",
    "Fill",
    "Heartbeat",
    "Intent",
    "IntentApproved",
    "IntentRejected",
    "MarketStatusChanged",
    "NonNegativeCount",
    "OrderUpdate",
    "Payload",
    "Position",
    "PositiveCount",
    "PositiveWholeCount",
    "Prediction",
    "PriceLevel",
    "PublicTrade",
    "RawSignal",
    "ResearchNote",
    "Ticker",
    "UtcDatetime",
    "decode",
    "encode",
    "new_envelope",
]


def _to_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


UtcDatetime = Annotated[AwareDatetime, AfterValidator(_to_utc)]
"""A timezone-aware datetime, converted to UTC. Naive datetimes are rejected."""

Ticker = Annotated[
    str, StringConstraints(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._-]+$")
]
"""A Kalshi market, event or series ticker, e.g. ``KXHIGHNY-26DEC01-B45.5``."""

Name = Annotated[str, StringConstraints(min_length=1, max_length=200, strip_whitespace=True)]


def _positive(count: Count) -> Count:
    if not count.is_positive():
        raise ValueError(f"count must be greater than 0, got {count}")
    return count


def _non_negative(count: Count) -> Count:
    if count.is_negative():
        raise ValueError(f"count must not be negative, got {count}")
    return count


def _whole(count: Count) -> Count:
    if not count.is_whole():
        raise ValueError(f"our own orders use whole contracts for now (ADR 0004), got {count}")
    return count


PositiveCount = Annotated[Count, AfterValidator(_positive)]
"""More than zero contracts; may be fractional, e.g. ``"3.50"`` (ADR 0004)."""

NonNegativeCount = Annotated[Count, AfterValidator(_non_negative)]
"""Zero or more contracts; may be fractional."""

PositiveWholeCount = Annotated[Count, AfterValidator(_positive), AfterValidator(_whole)]
"""A whole number of contracts above zero. Orders we create use these for now (ADR 0004)."""


class Payload(BaseModel):
    """Base class for every event payload."""

    model_config = ConfigDict(
        frozen=True, extra="forbid", strict=True, use_attribute_docstrings=True
    )

    EVENT_TYPE: ClassVar[str] = ""

    def event_type(self) -> str:
        """The envelope ``type`` for this payload."""
        return self.EVENT_TYPE


# --------------------------------------------------------------------- market data


class PriceLevel(BaseModel):
    """One price level of a book side: resting bids totalling ``count`` contracts."""

    model_config = ConfigDict(
        frozen=True, extra="forbid", strict=True, use_attribute_docstrings=True
    )

    price: Price
    count: PositiveCount


def _check_side(levels: tuple[PriceLevel, ...], side: str) -> None:
    prices = [level.price for level in levels]
    if any(p in (Price(0), Price(1)) for p in prices):
        raise ValueError(f"{side} bid prices must be strictly between 0 and 1")
    if any(a <= b for a, b in pairwise(prices)):
        raise ValueError(f"{side} bids must be unique and sorted best (highest) first")


class Book(Payload):
    """Full order book for one market (top levels, best first).

    Kalshi's book shows bids only. The best YES ask is $1 minus the best NO bid.
    """

    EVENT_TYPE: ClassVar[str] = "book.updated"

    market_ticker: Ticker
    seq: NonNegativeInt
    """Exchange sequence number of the last applied update."""
    yes_bids: tuple[PriceLevel, ...]
    no_bids: tuple[PriceLevel, ...]
    exchange_ts: UtcDatetime | None = None
    """Time the exchange reported, if any."""
    received_ts: UtcDatetime
    """Time the ingester received the update. Use this for freshness checks."""

    @model_validator(mode="after")
    def _sorted(self) -> Book:
        _check_side(self.yes_bids, "yes")
        _check_side(self.no_bids, "no")
        return self

    def best_yes_bid(self) -> Price | None:
        return self.yes_bids[0].price if self.yes_bids else None

    def best_no_bid(self) -> Price | None:
        return self.no_bids[0].price if self.no_bids else None

    def best_yes_ask(self) -> Price | None:
        """Cheapest price to buy YES: $1 minus the best NO bid."""
        best = self.best_no_bid()
        return best.complement() if best is not None else None

    def best_no_ask(self) -> Price | None:
        """Cheapest price to buy NO: $1 minus the best YES bid."""
        best = self.best_yes_bid()
        return best.complement() if best is not None else None

    def age(self, now: datetime) -> timedelta:
        """Time since ``received_ts``. ``now`` is passed in: strategies never read the clock."""
        return now - self.received_ts


class PublicTrade(Payload):
    """A trade printed on the public tape."""

    EVENT_TYPE: ClassVar[str] = "trade.public"

    market_ticker: Ticker
    trade_id: Name
    yes_price: Price
    count: PositiveCount
    taker_side: Side
    exchange_ts: UtcDatetime


class MarketStatusChanged(Payload):
    """A market changed lifecycle state."""

    EVENT_TYPE: ClassVar[str] = "market.status"

    market_ticker: Ticker
    status: MarketStatus
    result: Side | None = None
    """Winning side once determined or settled."""
    exchange_ts: UtcDatetime | None = None

    @model_validator(mode="after")
    def _result_only_when_resolved(self) -> MarketStatusChanged:
        resolved = self.status in (MarketStatus.DETERMINED, MarketStatus.SETTLED)
        if self.result is not None and not resolved:
            raise ValueError("result is only set when status is determined or settled")
        return self


# --------------------------------------------------------------------- signals and research


class RawSignal(Payload):
    """Outside data as fetched, stored with both fetch time and validity time."""

    EVENT_TYPE: ClassVar[str] = "signal.raw"

    signal_id: UUID
    provider: Name
    """Provider plugin name, e.g. ``nws``."""
    name: Name
    """What was fetched, e.g. ``hourly_forecast``."""
    subject: Name
    """What it is about, e.g. a station id such as ``KNYC``."""
    fetched_at: UtcDatetime
    """When we fetched it. Backtests may only use signals fetched before the decision time."""
    valid_from: UtcDatetime
    """Start of the period the data describes."""
    valid_to: UtcDatetime | None = None
    values: dict[str, JsonValue]
    """Provider-specific data. Not money, so plain JSON numbers are fine."""

    @model_validator(mode="after")
    def _valid_range(self) -> RawSignal:
        if self.valid_to is not None and self.valid_to < self.valid_from:
            raise ValueError("valid_to must not be before valid_from")
        return self


class ResearchNote(Payload):
    """LLM research output for one market."""

    EVENT_TYPE: ClassVar[str] = "research.note"

    note_id: UUID
    market_ticker: Ticker
    probability: Probability
    """Researched probability of YES."""
    rationale: str = Field(min_length=1)
    llm_model: Name
    sources: tuple[str, ...] = ()
    cost: Money
    """LLM spend for this note, counted against the daily budget."""
    as_of: UtcDatetime
    """Latest information time the note is based on."""


# --------------------------------------------------------------------- model and strategy


class Prediction(Payload):
    """A model's probability that a market resolves YES."""

    EVENT_TYPE: ClassVar[str] = "prediction"

    prediction_id: UUID
    market_ticker: Ticker
    model: Name
    model_version: Name
    probability: Probability
    as_of: UtcDatetime
    """Time of the newest input used. The prediction knows nothing after this."""
    expires_at: UtcDatetime
    """After this the prediction is stale and must not be traded on."""

    @model_validator(mode="after")
    def _expiry_after_as_of(self) -> Prediction:
        if self.expires_at <= self.as_of:
            raise ValueError("expires_at must be after as_of")
        return self


class Intent(Payload):
    """A strategy's request to trade. Only the risk engine can approve it."""

    EVENT_TYPE: ClassVar[str] = "trade.intent"

    intent_id: UUID
    strategy: Name
    market_ticker: Ticker
    side: Side
    action: Action
    limit_price: Price
    count: PositiveWholeCount
    """Whole contracts only, for now (ADR 0004)."""
    post_only: bool
    """True for a resting (maker) order that must not take liquidity."""
    prediction_id: UUID | None = None
    model_probability: Probability | None = None
    expected_edge: Money
    """Expected edge per contract after fees, in dollars."""
    reason: str = Field(min_length=1)


class Decision(Payload):
    """A strategy's decision for a market, recorded for trades and skips alike."""

    EVENT_TYPE: ClassVar[str] = "decision"

    decision_id: UUID
    strategy: Name
    market_ticker: Ticker
    outcome: DecisionOutcome
    reason: str = Field(min_length=1)
    prediction_id: UUID | None = None
    model_probability: Probability | None = None
    price: Price | None = None
    """Price the strategy evaluated."""
    fee: Money | None = None
    """Estimated fee per contract at that price."""
    edge: Money | None = None
    """Edge per contract after fees (may be negative for skips)."""
    intent_id: UUID | None = None
    """Set for trades; the intent sent to the risk engine."""

    @model_validator(mode="after")
    def _intent_matches_outcome(self) -> Decision:
        if self.outcome is DecisionOutcome.TRADE and self.intent_id is None:
            raise ValueError("a trade decision needs intent_id")
        if self.outcome is DecisionOutcome.SKIP and self.intent_id is not None:
            raise ValueError("a skip decision must not have intent_id")
        return self


# --------------------------------------------------------------------- risk


class IntentApproved(Payload):
    """Risk approved an intent, possibly for fewer contracts."""

    EVENT_TYPE: ClassVar[str] = "intent.approved"

    intent: Intent
    approved_count: PositiveWholeCount
    checks: tuple[Name, ...]
    """Names of the checks that passed."""

    @model_validator(mode="after")
    def _not_more_than_requested(self) -> IntentApproved:
        if self.approved_count > self.intent.count:
            raise ValueError("approved_count must not exceed the intent's count")
        return self


class IntentRejected(Payload):
    """Risk rejected an intent."""

    EVENT_TYPE: ClassVar[str] = "intent.rejected"

    intent: Intent
    reasons: tuple[Name, ...] = Field(min_length=1)
    """Why, one entry per failed check, e.g. ``max_event_exposure: 52.00 > 50.00``."""


# --------------------------------------------------------------------- execution and portfolio


class OrderUpdate(Payload):
    """Order state change. The envelope type is ``order.<status>``."""

    client_order_id: UUID
    """Our idempotency key, sent to Kalshi as client_order_id."""
    exchange_order_id: Name | None = None
    intent_id: UUID
    market_ticker: Ticker
    side: Side
    action: Action
    limit_price: Price
    count: PositiveCount
    filled_count: NonNegativeCount
    """May be fractional: a fractional counterparty can partly fill a whole-contract order."""
    remaining_count: NonNegativeCount
    status: OrderStatus
    reason: str | None = None
    """Why it was rejected or canceled, if known."""
    exchange_ts: UtcDatetime | None = None

    def event_type(self) -> str:
        return f"order.{self.status.value}"

    @model_validator(mode="after")
    def _counts(self) -> OrderUpdate:
        if self.filled_count > self.count:
            raise ValueError("filled_count must not exceed count")
        if self.remaining_count > self.count - self.filled_count:
            raise ValueError("remaining_count must not exceed count - filled_count")
        if self.status is OrderStatus.EXECUTED and self.filled_count != self.count:
            raise ValueError("an executed order is fully filled")
        if (
            self.status in (OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXECUTED)
            and not self.remaining_count.is_zero()
        ):
            raise ValueError(f"a {self.status.value} order has remaining_count 0")
        return self


class Fill(Payload):
    """One execution of one of our orders."""

    EVENT_TYPE: ClassVar[str] = "fill"

    fill_id: Name
    """Exchange trade id. Unique, used to deduplicate."""
    client_order_id: UUID
    exchange_order_id: Name
    market_ticker: Ticker
    side: Side
    action: Action
    price: Price
    count: PositiveCount
    fee: Money
    is_taker: bool
    exchange_ts: UtcDatetime

    @model_validator(mode="after")
    def _fee_non_negative(self) -> Fill:
        if self.fee.is_negative():
            raise ValueError("fee must not be negative")
        return self


class Position(Payload):
    """Current holding in one market."""

    EVENT_TYPE: ClassVar[str] = "position"

    market_ticker: Ticker
    position: Count
    """Signed contract count: positive is YES, negative is NO, 0 is flat."""
    average_price: Price | None = None
    """Average entry price of the side held; None when flat."""
    cost_basis: Money
    realized_pnl: Money
    fees_paid: Money
    as_of: UtcDatetime

    @classmethod
    def flat(cls, market_ticker: str, as_of: datetime) -> Position:
        """An empty position."""
        return cls(
            market_ticker=market_ticker,
            position=Count.zero(),
            cost_basis=Money.zero(),
            realized_pnl=Money.zero(),
            fees_paid=Money.zero(),
            as_of=as_of,
        )


# --------------------------------------------------------------------- system


class Heartbeat(Payload):
    """Liveness signal. The watchdog cancels all orders if execution or risk go quiet."""

    EVENT_TYPE: ClassVar[str] = "heartbeat"

    service: Source
    instance: Name
    started_at: UtcDatetime
    status: Literal["ok", "degraded"]
    detail: str | None = None


class Alert(Payload):
    """Something a human should know about."""

    EVENT_TYPE: ClassVar[str] = "alert"

    severity: AlertSeverity
    title: Name
    message: str
    dedupe_key: Name | None = None
    """Alerts with the same key are grouped by the notifier."""


# --------------------------------------------------------------------- registry


@dataclass(frozen=True, slots=True)
class EventSpec:
    """Where an event type is published and what its payload looks like."""

    event_type: str
    stream: Stream
    payload: type[Payload]


_SPECS: tuple[EventSpec, ...] = (
    EventSpec("book.updated", Stream.MD_BOOKS, Book),
    EventSpec("trade.public", Stream.MD_TRADES, PublicTrade),
    EventSpec("market.status", Stream.MD_STATUS, MarketStatusChanged),
    EventSpec("signal.raw", Stream.SIG_RAW, RawSignal),
    EventSpec("research.note", Stream.SIG_RESEARCH, ResearchNote),
    EventSpec("prediction", Stream.MODEL_PREDICTIONS, Prediction),
    EventSpec("trade.intent", Stream.STRAT_INTENTS, Intent),
    EventSpec("decision", Stream.STRAT_DECISIONS, Decision),
    EventSpec("intent.approved", Stream.RISK_APPROVED, IntentApproved),
    EventSpec("intent.rejected", Stream.RISK_REJECTED, IntentRejected),
    *(
        EventSpec(f"order.{status.value}", Stream.EXEC_ORDERS, OrderUpdate)
        for status in OrderStatus
    ),
    EventSpec("fill", Stream.EXEC_FILLS, Fill),
    EventSpec("position", Stream.PORTFOLIO_POSITIONS, Position),
    EventSpec("heartbeat", Stream.SYS_HEARTBEATS, Heartbeat),
    EventSpec("alert", Stream.SYS_ALERTS, Alert),
)

EVENT_SPECS: dict[str, EventSpec] = {spec.event_type: spec for spec in _SPECS}
"""Every event type, keyed by envelope ``type``."""


# --------------------------------------------------------------------- envelope


class Envelope[P: Payload](BaseModel):
    """The wrapper around every event on the bus."""

    model_config = ConfigDict(frozen=True, extra="forbid", use_attribute_docstrings=True)

    id: UUID
    type: str
    ts: UtcDatetime
    source: Source
    mode: Mode
    correlation_id: UUID
    """Shared by every event that stems from the same original trigger."""
    payload: P

    @model_validator(mode="after")
    def _type_matches_payload(self) -> Envelope[P]:
        spec = EVENT_SPECS.get(self.type)
        if spec is None:
            raise ValueError(f"unknown event type {self.type!r}")
        if not isinstance(self.payload, spec.payload):
            raise ValueError(
                f"event type {self.type!r} needs a {spec.payload.__name__} payload, "
                f"got {type(self.payload).__name__}"
            )
        if self.payload.event_type() != self.type:
            raise ValueError(
                f"payload is a {self.payload.event_type()!r} event, envelope says {self.type!r}"
            )
        return self

    @property
    def stream(self) -> Stream:
        """The Redis stream this event belongs on."""
        return EVENT_SPECS[self.type].stream


def new_envelope[P: Payload](
    payload: P,
    *,
    source: Source,
    mode: Mode,
    correlation_id: UUID | None = None,
    ts: datetime | None = None,
) -> Envelope[P]:
    """Wrap a payload with a fresh id.

    Pass the ``correlation_id`` of the event that caused this one. Leave it out
    only when starting a new chain (for example a new prediction). ``ts``
    defaults to now; pass it explicitly in backtests.
    """
    # Parametrize with the concrete payload class so Pydantic validates it exactly.
    envelope_type = cast(type[Envelope[P]], Envelope[type(payload)])  # type: ignore[misc]
    return envelope_type(
        id=uuid4(),
        type=payload.event_type(),
        ts=ts if ts is not None else datetime.now(UTC),
        source=source,
        mode=mode,
        correlation_id=correlation_id if correlation_id is not None else uuid4(),
        payload=payload,
    )


def encode(envelope: Envelope[Any]) -> str:
    """Serialize an envelope to a JSON string for the bus."""
    return envelope.model_dump_json()


def decode(data: str | bytes) -> Envelope[Any]:
    """Parse a JSON envelope, validating the payload against its type's model."""
    try:
        event_type = json.loads(data)["type"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError("not a JSON event envelope with a 'type' field") from exc
    spec = EVENT_SPECS.get(event_type) if isinstance(event_type, str) else None
    if spec is None:
        raise ValueError(f"unknown event type {event_type!r}")
    return Envelope[spec.payload].model_validate_json(data)  # type: ignore[name-defined]
