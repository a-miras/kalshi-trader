"""Request and response models: the API's contract with the dashboard.

FastAPI turns these into the OpenAPI schema (``docs/api/openapi.json``), from
which the dashboard generates its TypeScript types. Money, prices, probabilities
and contract counts are exact decimal strings, as everywhere else (ADR 0001).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from common.db.models import RiskVerdict
from common.enums import Action, DecisionOutcome, MarketStatus, Mode, OrderStatus, Side
from common.money import Count, Money, Price, Probability

__all__ = [
    "AuditEntry",
    "BookLevel",
    "BookSnapshot",
    "BotState",
    "DailyPnl",
    "DecisionOut",
    "FillOut",
    "HealthOut",
    "KillSwitchRequest",
    "LoginRequest",
    "MarketDetail",
    "MarketOut",
    "OrderOut",
    "Overview",
    "PositionOut",
    "PredictionOut",
    "ResumeRequest",
    "RiskLimitsOut",
    "ServiceHeartbeat",
    "SessionOut",
    "SettingsOut",
    "SettlementOut",
    "SignalOut",
    "StatusOut",
    "TradingModeName",
]


class _Out(BaseModel):
    """Base for responses read straight from database rows."""

    model_config = ConfigDict(from_attributes=True, frozen=True)


TradingModeName = Literal["paper", "demo", "live"]
"""Modes that can trade, so the ones with a kill switch (not ``backtest``)."""

Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]


# ===================================================================== auth and health


class LoginRequest(BaseModel):
    password: Annotated[str, Field(min_length=1, max_length=200)]


class SessionOut(BaseModel):
    authenticated: bool
    expires_at: datetime | None = None


class HealthOut(BaseModel):
    """Public liveness check. Says only whether the API can reach its stores."""

    status: Literal["ok", "degraded"]
    database: bool
    redis: bool


# ===================================================================== markets


class MarketOut(_Out):
    ticker: str
    event_ticker: str
    series_ticker: str
    title: str
    subtitle: str | None
    category: str | None
    status: MarketStatus
    result: Side | None
    open_time: datetime | None
    close_time: datetime
    updated_at: datetime


class BookLevel(BaseModel):
    price: Price
    count: Count


class BookSnapshot(_Out):
    """The most recent stored order book for one market."""

    market_ticker: str
    received_ts: datetime
    exchange_ts: datetime | None
    seq: int
    yes_bids: list[BookLevel]
    no_bids: list[BookLevel]
    best_yes_bid: Price | None
    best_yes_ask: Price | None
    best_no_bid: Price | None
    best_no_ask: Price | None


class MarketDetail(MarketOut):
    rules_primary: str | None
    rules_secondary: str | None
    book: BookSnapshot | None = None


# ===================================================================== signals and predictions


class SignalOut(_Out):
    signal_id: uuid.UUID
    provider: str
    name: str
    subject: str
    fetched_at: datetime
    valid_from: datetime
    valid_to: datetime | None
    values: dict[str, Any]


class PredictionOut(_Out):
    prediction_id: uuid.UUID
    mode: Mode
    market_ticker: str
    model: str
    model_version: str
    probability: Probability
    as_of: datetime
    expires_at: datetime
    correlation_id: uuid.UUID


# ===================================================================== trading


class DecisionOut(_Out):
    """A strategy decision: a trade (with its intent and risk verdict) or a skip."""

    decision_id: uuid.UUID
    mode: Mode
    decided_at: datetime
    strategy: str
    market_ticker: str
    outcome: DecisionOutcome
    reason: str
    prediction_id: uuid.UUID | None
    model_probability: Probability | None
    price: Price | None
    fee: Money | None
    edge: Money | None
    intent_id: uuid.UUID | None
    intent: dict[str, Any] | None
    risk_verdict: RiskVerdict | None
    risk_approved_count: Count | None
    risk_reasons: list[Any] | None
    risk_decided_at: datetime | None
    correlation_id: uuid.UUID


class OrderOut(_Out):
    client_order_id: uuid.UUID
    exchange_order_id: str | None
    intent_id: uuid.UUID
    mode: Mode
    market_ticker: str
    side: Side
    action: Action
    limit_price: Price
    count: Count
    filled_count: Count
    remaining_count: Count
    post_only: bool
    status: OrderStatus
    reason: str | None
    exchange_ts: datetime | None
    correlation_id: uuid.UUID
    created_at: datetime
    updated_at: datetime


class FillOut(_Out):
    """One (paper or real) trade: part or all of an order that executed."""

    fill_id: str
    client_order_id: uuid.UUID
    exchange_order_id: str
    mode: Mode
    market_ticker: str
    side: Side
    action: Action
    price: Price
    count: Count
    fee: Money
    is_taker: bool
    exchange_ts: datetime
    correlation_id: uuid.UUID


class PositionOut(_Out):
    mode: Mode
    market_ticker: str
    position: Count
    """Signed: positive is YES contracts, negative is NO."""
    average_price: Price | None
    cost_basis: Money
    realized_pnl: Money
    fees_paid: Money
    as_of: datetime


class SettlementOut(_Out):
    mode: Mode
    market_ticker: str
    result: Side
    settled_at: datetime
    yes_count: Count
    no_count: Count
    revenue: Money
    fees: Money
    realized_pnl: Money


class DailyPnl(_Out):
    mode: Mode
    day: date
    starting_equity: Money
    ending_equity: Money
    peak_equity: Money
    realized_pnl: Money
    unrealized_pnl: Money
    fees: Money
    trade_count: int
    updated_at: datetime


# ===================================================================== control


class BotState(BaseModel):
    """Kill switch state for one mode. A mode with no row has trading off (fails closed)."""

    mode: Mode
    trading_enabled: bool
    reason: str | None
    tripped_at: datetime | None
    updated_by: str | None
    updated_at: datetime | None


class KillSwitchRequest(BaseModel):
    mode: TradingModeName
    reason: Reason = "stopped from the dashboard"


class ResumeRequest(BaseModel):
    mode: TradingModeName
    reason: Reason
    confirm: Literal[True]
    """Must be ``true``: turning trading on is deliberate."""


class AuditEntry(_Out):
    id: int
    ts: datetime
    actor: str
    action: str
    target: str | None
    mode: Mode | None
    details: dict[str, Any]
    correlation_id: uuid.UUID | None


class RiskLimitsOut(BaseModel):
    max_order_cost: Money
    max_market_exposure: Money
    max_event_exposure: Money
    max_category_exposure: str
    max_total_exposure: str
    max_daily_loss: str
    max_drawdown: str
    max_orders_per_minute: int
    min_edge: Money
    low_price_threshold: Price
    low_price_extra_margin: Money
    max_book_age_seconds: str
    kelly_fraction: str


class SettingsOut(BaseModel):
    """Effective configuration, read only. Secrets are never included."""

    mode: Mode
    kalshi_env: str
    dashboard_public_demo: bool
    llm_daily_budget_usd: Money
    risk: RiskLimitsOut


# ===================================================================== overview and status


class Overview(BaseModel):
    """Headline numbers for one mode, for the dashboard's first page."""

    mode: Mode
    as_of: datetime
    bot: BotState
    latest_pnl: DailyPnl | None
    open_positions: int
    open_orders: int
    fills_today: int
    decisions_today: int
    trades_today: int
    """Decisions today whose outcome was ``trade``."""
    realized_pnl_total: Money
    fees_total: Money


class ServiceHeartbeat(BaseModel):
    service: str
    instance: str
    status: str
    detail: str | None
    last_seen: datetime


class StatusOut(BaseModel):
    """What is running: last heartbeat per service and the newest stored data."""

    as_of: datetime
    heartbeats: list[ServiceHeartbeat]
    last_book_snapshot: datetime | None
    last_public_trade: datetime | None
    last_signal: datetime | None
    markets_open: int
