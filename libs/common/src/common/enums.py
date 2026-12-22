"""Enumerations shared by settings, events and domain models.

Values are lowercase strings so they read naturally in JSON, logs and the database.
"""

from enum import StrEnum

__all__ = [
    "Action",
    "AlertSeverity",
    "DecisionOutcome",
    "KalshiEnv",
    "MarketStatus",
    "Mode",
    "OrderStatus",
    "Side",
    "SnapshotOrigin",
    "Source",
    "Stream",
    "StrikeType",
]


class Mode(StrEnum):
    """Trading mode. Only market data source and execution adapter differ between modes."""

    BACKTEST = "backtest"  # recorded data replayed, simulated fills
    DEMO = "demo"  # Kalshi demo exchange, real orders on demo
    PAPER = "paper"  # live production prices, simulated fills
    LIVE = "live"  # live production prices, real orders


class KalshiEnv(StrEnum):
    """Which Kalshi exchange the base URLs point at."""

    DEMO = "demo"
    PROD = "prod"


class SnapshotOrigin(StrEnum):
    """Why an order book snapshot was stored (ADR 0009)."""

    EXCHANGE = "exchange"
    """Kalshi sent it: after a start, reconnect or resync. Changes just before it
    may be missing."""
    TIMER = "timer"
    """A copy of our own synced book. Nothing is missing before it."""


class Side(StrEnum):
    """Contract side. A YES contract pays $1 if the market resolves YES."""

    YES = "yes"
    NO = "no"


class Action(StrEnum):
    """Order action."""

    BUY = "buy"
    SELL = "sell"


class MarketStatus(StrEnum):
    """Lifecycle of a market, normalized from Kalshi's market and lifecycle data."""

    UNOPENED = "unopened"
    OPEN = "open"
    PAUSED = "paused"
    CLOSED = "closed"
    DETERMINED = "determined"
    SETTLED = "settled"


class OrderStatus(StrEnum):
    """Order state reported by the execution service. Event type is ``order.<status>``."""

    SUBMITTED = "submitted"  # sent to the exchange, not yet acknowledged
    RESTING = "resting"  # acknowledged and on the book (possibly partially filled)
    CANCELED = "canceled"  # removed; remaining count is 0
    REJECTED = "rejected"  # refused by the exchange or the adapter
    EXECUTED = "executed"  # fully filled


class DecisionOutcome(StrEnum):
    """What a strategy decided for a market. Skips are recorded too."""

    TRADE = "trade"
    SKIP = "skip"


class AlertSeverity(StrEnum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


class Source(StrEnum):
    """The service that produced an event."""

    INGESTER = "ingester"
    SIGNALS = "signals"
    RESEARCH = "research"
    ENGINE = "engine"
    STRATEGY = "strategy"
    RISK = "risk"
    EXECUTION = "execution"
    PORTFOLIO = "portfolio"
    API = "api"
    SCHEDULER = "scheduler"
    BACKTEST = "backtest"


class StrikeType(StrEnum):
    """Which values of the measured quantity make a market resolve YES (Kalshi's names)."""

    GREATER = "greater"  # above floor_strike
    LESS = "less"  # below cap_strike
    BETWEEN = "between"  # from floor_strike to cap_strike, both included


class Stream(StrEnum):
    """Redis Streams names (README, "Contracts between services")."""

    MD_BOOKS = "md.books"
    MD_TRADES = "md.trades"
    MD_STATUS = "md.status"
    SIG_RAW = "sig.raw"
    SIG_RESEARCH = "sig.research"
    MODEL_PREDICTIONS = "model.predictions"
    STRAT_INTENTS = "strat.intents"
    STRAT_DECISIONS = "strat.decisions"
    RISK_APPROVED = "risk.approved"
    RISK_REJECTED = "risk.rejected"
    EXEC_ORDERS = "exec.orders"
    EXEC_FILLS = "exec.fills"
    PORTFOLIO_POSITIONS = "portfolio.positions"
    SYS_HEARTBEATS = "sys.heartbeats"
    SYS_ALERTS = "sys.alerts"
