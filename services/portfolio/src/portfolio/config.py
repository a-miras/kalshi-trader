"""Service settings, from ``PORTFOLIO_*`` environment variables (and ``.env``)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from pydantic import Field, PositiveFloat, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from common.config import Settings
from common.enums import KalshiEnv, Mode
from common.money import Money

__all__ = ["PortfolioSettings", "load_portfolio_settings", "price_source"]


class PortfolioSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PORTFOLIO_", extra="ignore", frozen=True, validate_default=True
    )

    paper_starting_cash: Money = Money("1000")
    """Pretend money paper mode starts with. Recorded on the first run; changing it
    later is refused, because it would look like a sudden gain or loss."""
    refresh_interval: Annotated[float, Field(gt=0, le=60)] = 30.0
    """Seconds between updates of the account value. At most a minute (ADR 0006)."""
    check_interval: PositiveFloat = 60.0
    """Seconds between looking for market results and checking our own records."""
    fill_lookback_days: PositiveFloat = 3.0
    """How far back fills are compared with Kalshi's on each check (demo)."""
    heartbeat_interval: PositiveFloat = 15.0
    metrics_port: Annotated[int, Field(ge=0, le=65535)] = 9106
    """Prometheus metrics port; 0 turns the metrics server off."""

    @field_validator("paper_starting_cash")
    @classmethod
    def _above_zero(cls, value: Money) -> Money:
        if value <= Money.zero():
            raise ValueError("must be above zero")
        return value


class _PriceSource(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="INGESTER_", extra="ignore", frozen=True)

    kalshi_env: KalshiEnv | None = None

    @field_validator("kalshi_env", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value


def price_source(settings: Settings, env_file: str | Path | None = ".env") -> KalshiEnv:
    """The exchange our prices come from, so results must come from it too.

    Demo and production use the same tickers. Paper mode may read production prices
    (``INGESTER_KALSHI_ENV``, ADR 0009) while ``KALSHI_ENV`` stays on demo.
    """
    if settings.mode is not Mode.PAPER:
        return settings.kalshi_env
    own = _PriceSource(_env_file=Path(env_file) if env_file is not None else None)
    return own.kalshi_env or settings.kalshi_env


def load_portfolio_settings(env_file: str | Path | None = ".env") -> PortfolioSettings:
    """Load from the environment plus ``env_file`` if it exists (None ignores files)."""
    return PortfolioSettings(_env_file=Path(env_file) if env_file is not None else None)
