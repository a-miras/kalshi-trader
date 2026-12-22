"""Service settings, from ``EXECUTION_*`` environment variables (and ``.env``)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Annotated

from pydantic import Field, PositiveFloat, PositiveInt
from pydantic_settings import BaseSettings, SettingsConfigDict

__all__ = ["ExecutionSettings", "load_execution_settings"]


class ExecutionSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="EXECUTION_", extra="ignore", frozen=True, validate_default=True
    )

    max_approval_age_seconds: Annotated[float, Field(gt=0, le=300)] = 30.0
    """Older approvals are refused, for example a backlog after a restart. Never over
    5 minutes: the risk engine stops reserving room for them after 10 (ADR 0006)."""
    unconfirmed_seconds: PositiveFloat = 60.0
    """How long to look for an order whose outcome is unknown before giving up on it."""
    group_contracts_limit: PositiveInt = 1000
    """Contracts that may fill within 15 seconds before Kalshi cancels everything.
    The largest order the risk engine allows by default is 1000 contracts ($10 at 1 cent)."""
    monitor_interval: PositiveFloat = 1.0
    """Seconds between checks of the kill switch and of every working order."""
    sweep_interval: PositiveFloat = 60.0
    """Seconds between searches for orders on Kalshi that should no longer be there."""
    heartbeat_interval: PositiveFloat = 15.0
    metrics_port: Annotated[int, Field(ge=0, le=65535)] = 9105
    """Prometheus metrics port; 0 turns the metrics server off."""

    @property
    def max_approval_age(self) -> timedelta:
        return timedelta(seconds=self.max_approval_age_seconds)

    @property
    def unconfirmed(self) -> timedelta:
        return timedelta(seconds=self.unconfirmed_seconds)


def load_execution_settings(env_file: str | Path | None = ".env") -> ExecutionSettings:
    """Load from the environment plus ``env_file`` if it exists (None ignores files)."""
    return ExecutionSettings(_env_file=Path(env_file) if env_file is not None else None)
