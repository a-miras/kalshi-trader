"""Service settings, from ``STRATEGY_*`` environment variables (and ``.env``).

The minimum edge, low-price margin, order cost and book age are the risk
engine's ``RISK_*`` limits (:class:`common.config.RiskLimits`), used by both.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated

from pydantic import Field, PositiveFloat
from pydantic_settings import BaseSettings, SettingsConfigDict

from common.money import Money

__all__ = ["StrategySettings", "load_strategy_settings"]


class StrategySettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="STRATEGY_", extra="ignore", frozen=True, validate_default=True
    )

    model_weight: Annotated[Decimal, Field(gt=0, le=1, allow_inf_nan=False)] = Decimal("0.5")
    """The model's share of a contract's worth; the rest is the market's own price."""
    allow_take: bool = False
    """Whether it may buy at once, or only place waiting orders."""
    take_edge: Money = Money("0.06")
    """Edge per contract after fees needed to buy at once instead of resting a bid."""
    exit_edge: Money = Money("0.03")
    """How much more than their worth, after fees, held contracts must fetch to be sold."""
    retry_seconds: PositiveFloat = 300.0
    """Wait after a rejection before asking again on the same prediction."""
    answer_seconds: PositiveFloat = 60.0
    """How long to wait for the risk engine. It rejects intents older than 30 s."""
    order_seconds: PositiveFloat = 600.0
    """How long an approval without an order blocks its market. The risk engine
    reserves room for it for as long."""
    refresh_interval: PositiveFloat = 1.0
    """Seconds between reads of positions, orders and market status."""
    max_state_age_seconds: PositiveFloat = 10.0
    """With older state than this, nothing is traded."""
    heartbeat_interval: PositiveFloat = 15.0
    metrics_port: Annotated[int, Field(ge=0, le=65535)] = 9104
    """Prometheus metrics port; 0 turns the metrics server off."""

    @property
    def retry(self) -> timedelta:
        return timedelta(seconds=self.retry_seconds)

    @property
    def answer(self) -> timedelta:
        return timedelta(seconds=self.answer_seconds)

    @property
    def order(self) -> timedelta:
        return timedelta(seconds=self.order_seconds)

    @property
    def max_state_age(self) -> timedelta:
        return timedelta(seconds=self.max_state_age_seconds)


def load_strategy_settings(env_file: str | Path | None = ".env") -> StrategySettings:
    """Load from the environment plus ``env_file`` if it exists (None ignores files)."""
    return StrategySettings(_env_file=Path(env_file) if env_file is not None else None)
