"""Service settings, from ``RISKSVC_*`` environment variables (and ``.env``).

The limits themselves are ``RISK_*`` (:class:`common.config.RiskLimits`). These
have their own prefix because an unknown ``RISK_*`` name is refused at start-up.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Annotated

from pydantic import Field, PositiveFloat
from pydantic_settings import BaseSettings, SettingsConfigDict

__all__ = ["RiskServiceSettings", "load_risk_settings"]


class RiskServiceSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="RISKSVC_", extra="ignore", frozen=True, validate_default=True
    )

    max_intent_age_seconds: PositiveFloat = 30.0
    """Older intents are rejected, for example a backlog after a restart."""
    max_bankroll_age_seconds: PositiveFloat = 300.0
    """Older ``pnl_daily`` figures count as unknown."""
    reservation_seconds: PositiveFloat = 600.0
    """How long an approval without an order counts as exposure. Execution must not
    act on an approval older than this."""
    decision_timeout: PositiveFloat = 10.0
    """An intent that can't be judged in this many seconds is rejected."""
    monitor_interval: PositiveFloat = 5.0
    """Seconds between checks of the loss limits."""
    heartbeat_interval: PositiveFloat = 15.0
    metrics_port: Annotated[int, Field(ge=0, le=65535)] = 9103
    """Prometheus metrics port; 0 turns the metrics server off."""

    @property
    def max_intent_age(self) -> timedelta:
        return timedelta(seconds=self.max_intent_age_seconds)

    @property
    def max_bankroll_age(self) -> timedelta:
        return timedelta(seconds=self.max_bankroll_age_seconds)

    @property
    def reservation(self) -> timedelta:
        return timedelta(seconds=self.reservation_seconds)


def load_risk_settings(env_file: str | Path | None = ".env") -> RiskServiceSettings:
    """Load from the environment plus ``env_file`` if it exists (None ignores files)."""
    return RiskServiceSettings(_env_file=Path(env_file) if env_file is not None else None)
