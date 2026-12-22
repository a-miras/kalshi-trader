"""SQLAlchemy models for the system of record (README, "Database tables").

One class per table. Classes end in ``Row`` so they are not confused with the
event payloads in :mod:`common.events` (for example ``Book`` is the event and
``OrderbookSnapshotRow`` is its stored form).

Conventions (ADR 0002):

* Money ``NUMERIC(14,4)``, prices and probabilities ``NUMERIC(5,4)``, contract
  counts ``NUMERIC(12,2)``: read back as :class:`~common.money.Money`,
  :class:`~common.money.Price`, :class:`~common.money.Probability` and
  :class:`~common.money.Count`. Never floats. Counts may be fractional (ADR 0004).
* Every timestamp is ``timestamptz`` and must be timezone-aware.
* Enums are text plus a CHECK constraint, using the WP0.2 enum values.
* Trading tables carry ``mode`` so paper, demo and live data never mix, and
  ``correlation_id`` from the event envelope for tracing.
* Rows from the outside world store when they were fetched and the time they
  describe, so backtests stay point-in-time correct.

The schema itself is created by Alembic migrations in ``migrations/``; a test
checks that these models and the migrations agree.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from common.db.types import (
    CountChangeType,
    CountType,
    MoneyType,
    PriceType,
    ProbabilityType,
    UtcDateTime,
    str_enum,
)
from common.enums import (
    Action,
    DecisionOutcome,
    KalshiEnv,
    MarketStatus,
    Mode,
    OrderStatus,
    Side,
    SnapshotOrigin,
)
from common.money import Count, Money, Price, Probability

__all__ = [
    "HYPERTABLES",
    "AuditLogRow",
    "Base",
    "BotStateRow",
    "DecisionRow",
    "EventRow",
    "FillRow",
    "MarketRow",
    "ModelStatus",
    "ModelVersionRow",
    "OrderRow",
    "OrderbookDeltaRow",
    "OrderbookSnapshotRow",
    "PnlDailyRow",
    "PositionRow",
    "PredictionRow",
    "PublicTradeRow",
    "RawSignalRow",
    "ResearchNoteRow",
    "RiskVerdict",
    "SeriesRow",
    "SettlementRow",
]

# Stable constraint names, so migrations can refer to (and drop) them reliably.
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

TICKER = String(128)
NAME = String(200)

HYPERTABLES: dict[str, str] = {
    "orderbook_snapshots": "received_ts",
    "orderbook_deltas": "received_ts",
    "trades_public": "exchange_ts",
    "raw_signals": "fetched_at",
}
"""TimescaleDB hypertables and their time-partitioning column.

They are created with ``create_default_indexes => false``; their time indexes
are declared on the models so models and migrations stay identical.
"""


class ModelStatus(StrEnum):
    """Lifecycle of a registered model version."""

    SHADOW = "shadow"  # runs alongside live, records would-be trades only
    LIVE = "live"  # its predictions are traded
    RETIRED = "retired"


class RiskVerdict(StrEnum):
    """The risk engine's answer to an intent, stored on its decision row."""

    APPROVED = "approved"
    REJECTED = "rejected"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def _created_at() -> Mapped[datetime]:
    return mapped_column(UtcDateTime(), nullable=False, server_default=func.now())


def _mode() -> Mapped[Mode]:
    return mapped_column(str_enum(Mode, "mode"), nullable=False)


def _kalshi_env() -> Mapped[KalshiEnv | None]:
    """Which exchange the row came from. NULL on rows stored before ADR 0009."""
    return mapped_column(str_enum(KalshiEnv, "kalshi_env"))


def _json_object() -> Mapped[dict[str, Any]]:
    return mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))


# ===================================================================== reference data


class SeriesRow(Base):
    """A recurring market template, e.g. daily NYC high temperature."""

    __tablename__ = "series"

    ticker: Mapped[str] = mapped_column(TICKER, primary_key=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str | None] = mapped_column(String(64))
    frequency: Mapped[str | None] = mapped_column(String(32))
    maker_fee_multiplier: Mapped[Decimal] = mapped_column(
        Numeric(6, 4), nullable=False, server_default=text("0")
    )
    """M in the maker fee formula; 0 for most series."""
    raw: Mapped[dict[str, Any]] = _json_object()
    """The full API object as fetched, for fields not modelled yet."""
    fetched_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        CheckConstraint("maker_fee_multiplier >= 0", name="maker_fee_multiplier_non_negative"),
    )


class EventRow(Base):
    """One instance of a series, often a set of mutually exclusive brackets."""

    __tablename__ = "events"

    event_ticker: Mapped[str] = mapped_column(TICKER, primary_key=True)
    series_ticker: Mapped[str] = mapped_column(
        TICKER, ForeignKey("series.ticker"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(Text, nullable=False)
    sub_title: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(String(64))
    mutually_exclusive: Mapped[bool] = mapped_column(Boolean, nullable=False)
    strike_date: Mapped[datetime | None] = mapped_column(UtcDateTime())
    raw: Mapped[dict[str, Any]] = _json_object()
    fetched_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = _created_at()


class MarketRow(Base):
    """One yes/no contract. Status and result are updated from ``market.status`` events."""

    __tablename__ = "markets"

    ticker: Mapped[str] = mapped_column(TICKER, primary_key=True)
    event_ticker: Mapped[str] = mapped_column(
        TICKER, ForeignKey("events.event_ticker"), nullable=False, index=True
    )
    series_ticker: Mapped[str] = mapped_column(
        TICKER, ForeignKey("series.ticker"), nullable=False, index=True
    )
    title: Mapped[str] = mapped_column(Text, nullable=False)
    subtitle: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[MarketStatus] = mapped_column(
        str_enum(MarketStatus, "status"), nullable=False, index=True
    )
    result: Mapped[Side | None] = mapped_column(str_enum(Side, "result"))
    open_time: Mapped[datetime | None] = mapped_column(UtcDateTime())
    close_time: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False, index=True)
    rules_primary: Mapped[str | None] = mapped_column(Text)
    rules_secondary: Mapped[str | None] = mapped_column(Text)
    raw: Mapped[dict[str, Any]] = _json_object()
    fetched_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    updated_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        CheckConstraint(
            "result IS NULL OR status IN ('determined', 'settled')",
            name="result_only_when_resolved",
        ),
    )


# ===================================================================== market data (hypertables)


class OrderbookSnapshotRow(Base):
    """Stored ``book.updated`` events. Hypertable on ``received_ts``."""

    __tablename__ = "orderbook_snapshots"

    market_ticker: Mapped[str] = mapped_column(
        TICKER, ForeignKey("markets.ticker"), primary_key=True
    )
    received_ts: Mapped[datetime] = mapped_column(UtcDateTime(), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    exchange_ts: Mapped[datetime | None] = mapped_column(UtcDateTime())
    yes_bids: Mapped[list[Any]] = mapped_column(JSONB, nullable=False)
    """Levels best first: ``[{"price": "0.4200", "count": "10.00"}, ...]`` (exact strings)."""
    no_bids: Mapped[list[Any]] = mapped_column(JSONB, nullable=False)
    best_yes_bid: Mapped[Price | None] = mapped_column(PriceType())
    best_yes_ask: Mapped[Price | None] = mapped_column(PriceType())
    best_no_bid: Mapped[Price | None] = mapped_column(PriceType())
    best_no_ask: Mapped[Price | None] = mapped_column(PriceType())
    origin: Mapped[SnapshotOrigin | None] = mapped_column(str_enum(SnapshotOrigin, "origin"))
    """NULL on rows stored before ADR 0009: don't replay from them."""
    kalshi_env: Mapped[KalshiEnv | None] = _kalshi_env()

    __table_args__ = (
        CheckConstraint("seq >= 0", name="seq_non_negative"),
        Index("ix_orderbook_snapshots_received_ts", "received_ts"),
    )


class OrderbookDeltaRow(Base):
    """One change to one price level, applied to a synced book (ADR 0009).

    Hypertable on ``received_ts``. With ``orderbook_snapshots`` it gives the book
    at any recorded moment: see :mod:`common.book_history`.
    """

    __tablename__ = "orderbook_deltas"

    market_ticker: Mapped[str] = mapped_column(
        TICKER, ForeignKey("markets.ticker"), primary_key=True
    )
    received_ts: Mapped[datetime] = mapped_column(UtcDateTime(), primary_key=True)
    """Strictly increasing within one ingester run, so it orders all stored rows."""
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    """WebSocket sequence number. Restarts on reconnect."""
    exchange_ts: Mapped[datetime | None] = mapped_column(UtcDateTime())
    clock: Mapped[int | None] = mapped_column(BigInteger)
    """Kalshi's exchange clock. Changes from one exchange event share it."""
    side: Mapped[Side] = mapped_column(str_enum(Side, "side"), nullable=False)
    price: Mapped[Price] = mapped_column(PriceType(), nullable=False)
    delta: Mapped[Decimal] = mapped_column(CountChangeType(), nullable=False)
    """Contracts added (positive) or removed (negative) at ``price``."""
    kalshi_env: Mapped[KalshiEnv] = mapped_column(str_enum(KalshiEnv, "kalshi_env"), nullable=False)

    __table_args__ = (
        CheckConstraint("seq >= 0", name="seq_non_negative"),
        CheckConstraint("delta <> 0", name="delta_not_zero"),
        Index("ix_orderbook_deltas_received_ts", "received_ts"),
    )


class PublicTradeRow(Base):
    """Stored ``trade.public`` events. Hypertable on ``exchange_ts``."""

    __tablename__ = "trades_public"

    trade_id: Mapped[str] = mapped_column(NAME, primary_key=True)
    exchange_ts: Mapped[datetime] = mapped_column(UtcDateTime(), primary_key=True)
    market_ticker: Mapped[str] = mapped_column(TICKER, ForeignKey("markets.ticker"), nullable=False)
    yes_price: Mapped[Price] = mapped_column(PriceType(), nullable=False)
    count: Mapped[Count] = mapped_column(CountType(), nullable=False)
    taker_side: Mapped[Side] = mapped_column(str_enum(Side, "taker_side"), nullable=False)
    received_ts: Mapped[datetime] = _created_at()
    kalshi_env: Mapped[KalshiEnv | None] = _kalshi_env()

    __table_args__ = (
        CheckConstraint("count > 0", name="count_positive"),
        Index("ix_trades_public_market_ticker_exchange_ts", "market_ticker", "exchange_ts"),
        Index("ix_trades_public_exchange_ts", "exchange_ts"),
    )


class RawSignalRow(Base):
    """Stored ``signal.raw`` events. Hypertable on ``fetched_at``.

    ``fetched_at`` is when we learned it; ``valid_from``/``valid_to`` is the
    period it describes. Backtests filter on ``fetched_at`` to avoid look-ahead.
    """

    __tablename__ = "raw_signals"

    signal_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    fetched_at: Mapped[datetime] = mapped_column(UtcDateTime(), primary_key=True)
    provider: Mapped[str] = mapped_column(NAME, nullable=False)
    name: Mapped[str] = mapped_column(NAME, nullable=False)
    subject: Mapped[str] = mapped_column(NAME, nullable=False)
    valid_from: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    valid_to: Mapped[datetime | None] = mapped_column(UtcDateTime())
    values: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)

    __table_args__ = (
        CheckConstraint("valid_to IS NULL OR valid_to >= valid_from", name="valid_range"),
        Index("ix_raw_signals_lookup", "provider", "name", "subject", "fetched_at"),
        Index("ix_raw_signals_fetched_at", "fetched_at"),
    )


# ===================================================================== models and research


class ModelVersionRow(Base):
    """A registered model version. Every prediction names one."""

    __tablename__ = "model_versions"

    model: Mapped[str] = mapped_column(NAME, primary_key=True)
    version: Mapped[str] = mapped_column(NAME, primary_key=True)
    status: Mapped[ModelStatus] = mapped_column(str_enum(ModelStatus, "status"), nullable=False)
    params: Mapped[dict[str, Any]] = _json_object()
    metrics: Mapped[dict[str, Any]] = _json_object()
    artifact_uri: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()


class PredictionRow(Base):
    """Stored ``prediction`` events."""

    __tablename__ = "predictions"

    prediction_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    mode: Mapped[Mode] = _mode()
    market_ticker: Mapped[str] = mapped_column(TICKER, ForeignKey("markets.ticker"), nullable=False)
    model: Mapped[str] = mapped_column(NAME, nullable=False)
    model_version: Mapped[str] = mapped_column(NAME, nullable=False)
    probability: Mapped[Probability] = mapped_column(ProbabilityType(), nullable=False)
    as_of: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    correlation_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        ForeignKeyConstraint(
            ["model", "model_version"],
            ["model_versions.model", "model_versions.version"],
            name="fk_predictions_model_version_model_versions",
        ),
        CheckConstraint("expires_at > as_of", name="expires_after_as_of"),
        Index("ix_predictions_market_ticker_as_of", "market_ticker", "as_of"),
    )


class ResearchNoteRow(Base):
    """Stored ``research.note`` events."""

    __tablename__ = "research_notes"

    note_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    market_ticker: Mapped[str] = mapped_column(TICKER, ForeignKey("markets.ticker"), nullable=False)
    probability: Mapped[Probability] = mapped_column(ProbabilityType(), nullable=False)
    rationale: Mapped[str] = mapped_column(Text, nullable=False)
    llm_model: Mapped[str] = mapped_column(NAME, nullable=False)
    sources: Mapped[list[Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    cost: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    """LLM spend; summed per day against LLM_DAILY_BUDGET_USD."""
    as_of: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    correlation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        CheckConstraint("cost >= 0", name="cost_non_negative"),
        Index("ix_research_notes_market_ticker_as_of", "market_ticker", "as_of"),
        Index("ix_research_notes_created_at", "created_at"),
    )


# ===================================================================== decisions and risk


class DecisionRow(Base):
    """Every strategy decision, trades and skips alike (ADR 0002).

    A trade's intent is stored here (``intent_id`` + ``intent`` JSON), and the
    risk engine records its verdict on the same row.
    """

    __tablename__ = "decisions"

    decision_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    mode: Mapped[Mode] = _mode()
    decided_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    strategy: Mapped[str] = mapped_column(NAME, nullable=False)
    market_ticker: Mapped[str] = mapped_column(TICKER, ForeignKey("markets.ticker"), nullable=False)
    outcome: Mapped[DecisionOutcome] = mapped_column(
        str_enum(DecisionOutcome, "outcome"), nullable=False
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    prediction_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("predictions.prediction_id")
    )
    model_probability: Mapped[Probability | None] = mapped_column(ProbabilityType())
    price: Mapped[Price | None] = mapped_column(PriceType())
    fee: Mapped[Money | None] = mapped_column(MoneyType())
    edge: Mapped[Money | None] = mapped_column(MoneyType())
    intent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, unique=True)
    intent: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    """The full ``trade.intent`` payload for trades."""
    risk_verdict: Mapped[RiskVerdict | None] = mapped_column(str_enum(RiskVerdict, "risk_verdict"))
    risk_approved_count: Mapped[Count | None] = mapped_column(CountType())
    risk_reasons: Mapped[list[Any] | None] = mapped_column(JSONB)
    risk_decided_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    correlation_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "(outcome = 'trade') = (intent_id IS NOT NULL AND intent IS NOT NULL)",
            name="intent_only_for_trades",
        ),
        CheckConstraint(
            "risk_verdict IS NULL OR intent_id IS NOT NULL", name="verdict_needs_intent"
        ),
        CheckConstraint(
            "(risk_verdict IS NULL AND risk_decided_at IS NULL)"
            " OR (risk_verdict IS NOT NULL AND risk_decided_at IS NOT NULL)",
            name="verdict_has_time",
        ),
        CheckConstraint(
            "(risk_verdict = 'approved') = (risk_approved_count IS NOT NULL)"
            " OR risk_verdict IS NULL",
            name="approved_count_only_when_approved",
        ),
        CheckConstraint(
            "risk_approved_count IS NULL OR risk_approved_count > 0",
            name="approved_count_positive",
        ),
        CheckConstraint("fee IS NULL OR fee >= 0", name="fee_non_negative"),
        Index("ix_decisions_mode_decided_at", "mode", "decided_at"),
        Index("ix_decisions_market_ticker_decided_at", "market_ticker", "decided_at"),
    )


# ===================================================================== execution and portfolio


class OrderRow(Base):
    """Our orders; updated from ``order.*`` events. Keyed by our idempotency key."""

    __tablename__ = "orders"

    client_order_id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    exchange_order_id: Mapped[str | None] = mapped_column(NAME, unique=True)
    intent_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("decisions.intent_id"), nullable=False, index=True
    )
    mode: Mapped[Mode] = _mode()
    market_ticker: Mapped[str] = mapped_column(TICKER, ForeignKey("markets.ticker"), nullable=False)
    side: Mapped[Side] = mapped_column(str_enum(Side, "side"), nullable=False)
    action: Mapped[Action] = mapped_column(str_enum(Action, "action"), nullable=False)
    limit_price: Mapped[Price] = mapped_column(PriceType(), nullable=False)
    count: Mapped[Count] = mapped_column(CountType(), nullable=False)
    filled_count: Mapped[Count] = mapped_column(CountType(), nullable=False)
    remaining_count: Mapped[Count] = mapped_column(CountType(), nullable=False)
    post_only: Mapped[bool] = mapped_column(Boolean, nullable=False)
    status: Mapped[OrderStatus] = mapped_column(str_enum(OrderStatus, "status"), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    exchange_ts: Mapped[datetime | None] = mapped_column(UtcDateTime())
    correlation_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        CheckConstraint("count > 0", name="count_positive"),
        CheckConstraint("filled_count >= 0 AND filled_count <= count", name="filled_within_count"),
        CheckConstraint(
            "remaining_count >= 0 AND remaining_count <= count - filled_count",
            name="remaining_within_unfilled",
        ),
        CheckConstraint("status <> 'executed' OR filled_count = count", name="executed_is_full"),
        CheckConstraint(
            "status NOT IN ('canceled', 'rejected', 'executed') OR remaining_count = 0",
            name="closed_has_no_remaining",
        ),
        Index("ix_orders_mode_status", "mode", "status"),
    )


class FillRow(Base):
    """Stored ``fill`` events. ``fill_id`` (the exchange trade id) deduplicates."""

    __tablename__ = "fills"

    fill_id: Mapped[str] = mapped_column(NAME, primary_key=True)
    client_order_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("orders.client_order_id"), nullable=False, index=True
    )
    exchange_order_id: Mapped[str] = mapped_column(NAME, nullable=False)
    mode: Mapped[Mode] = _mode()
    market_ticker: Mapped[str] = mapped_column(TICKER, ForeignKey("markets.ticker"), nullable=False)
    side: Mapped[Side] = mapped_column(str_enum(Side, "side"), nullable=False)
    action: Mapped[Action] = mapped_column(str_enum(Action, "action"), nullable=False)
    price: Mapped[Price] = mapped_column(PriceType(), nullable=False)
    count: Mapped[Count] = mapped_column(CountType(), nullable=False)
    fee: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    is_taker: Mapped[bool] = mapped_column(Boolean, nullable=False)
    exchange_ts: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    correlation_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    received_ts: Mapped[datetime] = _created_at()

    __table_args__ = (
        CheckConstraint("count > 0", name="count_positive"),
        CheckConstraint("fee >= 0", name="fee_non_negative"),
        Index("ix_fills_mode_exchange_ts", "mode", "exchange_ts"),
    )


class PositionRow(Base):
    """Current holding per mode and market (``position`` events)."""

    __tablename__ = "positions"

    mode: Mapped[Mode] = mapped_column(str_enum(Mode, "mode"), primary_key=True)
    market_ticker: Mapped[str] = mapped_column(
        TICKER, ForeignKey("markets.ticker"), primary_key=True
    )
    position: Mapped[Count] = mapped_column(CountType(), nullable=False)
    """Signed contract count: positive is YES, negative is NO."""
    average_price: Mapped[Price | None] = mapped_column(PriceType())
    cost_basis: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    realized_pnl: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    fees_paid: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    as_of: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)

    __table_args__ = (
        CheckConstraint("fees_paid >= 0", name="fees_paid_non_negative"),
        CheckConstraint("position <> 0 OR average_price IS NULL", name="flat_has_no_average_price"),
    )


class SettlementRow(Base):
    """How a market settled for our position in one mode."""

    __tablename__ = "settlements"

    mode: Mapped[Mode] = mapped_column(str_enum(Mode, "mode"), primary_key=True)
    market_ticker: Mapped[str] = mapped_column(
        TICKER, ForeignKey("markets.ticker"), primary_key=True
    )
    result: Mapped[Side] = mapped_column(str_enum(Side, "result"), nullable=False)
    settled_at: Mapped[datetime] = mapped_column(UtcDateTime(), nullable=False)
    yes_count: Mapped[Count] = mapped_column(CountType(), nullable=False)
    no_count: Mapped[Count] = mapped_column(CountType(), nullable=False)
    revenue: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    """Payout received at settlement ($1 per winning contract)."""
    fees: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    realized_pnl: Mapped[Money] = mapped_column(MoneyType(), nullable=False)

    __table_args__ = (
        CheckConstraint("yes_count >= 0 AND no_count >= 0", name="counts_non_negative"),
        CheckConstraint("revenue >= 0", name="revenue_non_negative"),
        CheckConstraint("fees >= 0", name="fees_non_negative"),
    )


class PnlDailyRow(Base):
    """Daily P&L and equity per mode. Feeds the daily-loss and drawdown limits."""

    __tablename__ = "pnl_daily"

    mode: Mapped[Mode] = mapped_column(str_enum(Mode, "mode"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    starting_equity: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    ending_equity: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    peak_equity: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    """Highest equity to date, for the drawdown limit."""
    realized_pnl: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    unrealized_pnl: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    fees: Mapped[Money] = mapped_column(MoneyType(), nullable=False)
    trade_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    updated_at: Mapped[datetime] = _created_at()

    __table_args__ = (
        CheckConstraint("fees >= 0", name="fees_non_negative"),
        CheckConstraint("trade_count >= 0", name="trade_count_non_negative"),
    )


# ===================================================================== system


class BotStateRow(Base):
    """Kill switch layer 1. Every service checks ``trading_enabled`` for its mode.

    Fails closed: rows are created with trading disabled, and trading must be
    switched on deliberately.
    """

    __tablename__ = "bot_state"

    mode: Mapped[Mode] = mapped_column(str_enum(Mode, "mode"), primary_key=True)
    trading_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    reason: Mapped[str | None] = mapped_column(Text)
    """Why trading was last disabled, e.g. ``daily loss limit``."""
    tripped_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    updated_by: Mapped[str] = mapped_column(NAME, nullable=False)
    updated_at: Mapped[datetime] = _created_at()


class AuditLogRow(Base):
    """Append-only record of control actions. A trigger blocks UPDATE and DELETE."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    ts: Mapped[datetime] = _created_at()
    actor: Mapped[str] = mapped_column(NAME, nullable=False)
    """Who: a service name or the dashboard user."""
    action: Mapped[str] = mapped_column(NAME, nullable=False)
    """What, e.g. ``kill_switch.trip`` or ``settings.update``."""
    target: Mapped[str | None] = mapped_column(NAME)
    mode: Mapped[Mode | None] = mapped_column(str_enum(Mode, "mode"))
    details: Mapped[dict[str, Any]] = _json_object()
    correlation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)

    __table_args__ = (Index("ix_audit_log_ts", "ts"),)


def _add_unit_interval_checks() -> None:
    """Every Price or Probability column gets ``CHECK (<column> BETWEEN 0 AND 1)``.

    ``NUMERIC(5,4)`` alone would allow values up to 9.9999. NULLs pass, as usual
    for CHECK constraints, so optional columns stay optional.
    """
    for table in Base.metadata.tables.values():
        for column in table.columns:
            if isinstance(column.type, PriceType | ProbabilityType):
                table.append_constraint(
                    CheckConstraint(f"{column.name} BETWEEN 0 AND 1", name=f"{column.name}_range")
                )


_add_unit_interval_checks()
