"""Application settings, loaded from environment variables and an optional ``.env`` file.

Every service calls :func:`load_settings` once at startup. Invalid or unsafe
configuration raises immediately so a service never runs half-configured.

Risk limits are read from ``RISK_*`` variables (for example
``RISK_MAX_ORDER_COST=10``). Defaults follow the README's "Default risk limits"
table. This module only holds the values; the risk engine enforces them.
"""

from __future__ import annotations

import os
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any

from dotenv import dotenv_values
from pydantic import Field, PositiveInt, RedisDsn, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from common.enums import KalshiEnv, Mode
from common.money import Money, Price

__all__ = ["KALSHI_URLS", "RiskLimits", "Settings", "load_settings"]

# Kalshi endpoints from the official docs (README, "Configuration").
KALSHI_URLS: dict[KalshiEnv, tuple[str, str]] = {
    KalshiEnv.DEMO: (
        "https://external-api.demo.kalshi.co/trade-api/v2",
        "wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2",
    ),
    KalshiEnv.PROD: (
        "https://external-api.kalshi.com/trade-api/v2",
        "wss://external-api-ws.kalshi.com/trade-api/ws/v2",
    ),
}

# A fraction of bankroll, such as 0.40 for 40%.
Fraction = Annotated[Decimal, Field(gt=0, le=1, allow_inf_nan=False)]

_RISK_PREFIX = "RISK_"


class RiskLimits(BaseSettings):
    """Risk limits, read from ``RISK_*`` environment variables.

    The risk engine fails closed: any limit it cannot evaluate counts as breached.
    """

    model_config = SettingsConfigDict(
        env_prefix=_RISK_PREFIX, extra="ignore", frozen=True, validate_default=True
    )

    max_order_cost: Money = Money("10")
    """Maximum cost of a single order."""
    max_market_exposure: Money = Money("25")
    """Maximum open exposure in one market."""
    max_event_exposure: Money = Money("50")
    """Maximum open exposure across all markets of one event."""
    max_category_exposure: Fraction = Decimal("0.40")
    """Maximum open exposure in one category, as a fraction of bankroll."""
    max_total_exposure: Fraction = Decimal("0.70")
    """Maximum total open exposure, as a fraction of bankroll."""
    max_daily_loss: Fraction = Decimal("0.05")
    """Daily loss, as a fraction of bankroll, that trips the kill switch until the next day."""
    max_drawdown: Fraction = Decimal("0.20")
    """Drawdown from peak equity that stops trading until manual review."""
    max_orders_per_minute: PositiveInt = 30
    min_edge: Money = Money("0.03")
    """Minimum edge per contract after fees."""
    low_price_threshold: Price = Price("0.10")
    """Prices below this need ``low_price_extra_margin`` on top of ``min_edge``."""
    low_price_extra_margin: Money = Money("0.03")
    max_book_age: timedelta = timedelta(seconds=5)
    """Order book data older than this is stale. Env value in seconds."""
    kelly_fraction: Fraction = Decimal("0.25")
    """Fraction of full Kelly to bet, before the caps above."""

    @field_validator(
        "max_order_cost",
        "max_market_exposure",
        "max_event_exposure",
        "min_edge",
        "low_price_extra_margin",
    )
    @classmethod
    def _non_negative_money(cls, value: Money) -> Money:
        if value.is_negative():
            raise ValueError("must not be negative")
        return value

    @field_validator("max_order_cost", "max_market_exposure", "max_event_exposure")
    @classmethod
    def _positive_cap(cls, value: Money) -> Money:
        if value.is_zero():
            raise ValueError("must be greater than zero")
        return value

    @field_validator("max_book_age", mode="before")
    @classmethod
    def _seconds_from_env(cls, value: Any) -> Any:
        # Environment values are strings; "5" means 5 seconds (Pydantic would expect ISO 8601).
        if isinstance(value, str) and value.strip().replace(".", "", 1).isdigit():
            return timedelta(seconds=float(Decimal(value.strip())))
        return value

    @field_validator("max_book_age")
    @classmethod
    def _positive_age(cls, value: timedelta) -> timedelta:
        if value <= timedelta(0):
            raise ValueError("must be positive")
        return value


class Settings(BaseSettings):
    """All service configuration. Build it with :func:`load_settings`."""

    model_config = SettingsConfigDict(extra="ignore", frozen=True, validate_default=True)

    mode: Mode = Mode.PAPER
    kalshi_env: KalshiEnv = KalshiEnv.DEMO
    kalshi_key_id: str | None = None
    kalshi_private_key_path: Path | None = None

    database_url: SecretStr | None = None
    """SQLAlchemy URL, e.g. ``postgresql+asyncpg://...``. Secret because it holds a password."""
    redis_url: RedisDsn = RedisDsn("redis://localhost:6379/0")

    anthropic_api_key: SecretStr | None = None
    llm_daily_budget_usd: Money = Money("1.50")
    nws_user_agent: str = "kalshi-trader"
    alert_webhook_url: SecretStr | None = None
    dashboard_public_demo: bool = False

    risk: RiskLimits = Field(default_factory=RiskLimits)

    @field_validator(
        "kalshi_key_id",
        "kalshi_private_key_path",
        "database_url",
        "anthropic_api_key",
        "alert_webhook_url",
        mode="before",
    )
    @classmethod
    def _blank_is_none(cls, value: Any) -> Any:
        # `KEY=` in a .env file means "not set".
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("llm_daily_budget_usd")
    @classmethod
    def _budget_non_negative(cls, value: Money) -> Money:
        if value.is_negative():
            raise ValueError("must not be negative")
        return value

    @model_validator(mode="after")
    def _check_mode_safety(self) -> Settings:
        if self.mode is Mode.LIVE and self.kalshi_env is not KalshiEnv.PROD:
            raise ValueError("MODE=live requires KALSHI_ENV=prod")
        if self.mode is Mode.DEMO and self.kalshi_env is not KalshiEnv.DEMO:
            raise ValueError("MODE=demo requires KALSHI_ENV=demo")
        if self.mode in (Mode.DEMO, Mode.LIVE) and (
            self.kalshi_key_id is None or self.kalshi_private_key_path is None
        ):
            raise ValueError(
                f"MODE={self.mode} places real orders and needs "
                "KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PATH"
            )
        return self

    @property
    def kalshi_rest_url(self) -> str:
        return KALSHI_URLS[self.kalshi_env][0]

    @property
    def kalshi_ws_url(self) -> str:
        return KALSHI_URLS[self.kalshi_env][1]


def _check_unknown_risk_vars(env_file: Path | None) -> None:
    """Reject misspelled ``RISK_*`` variables instead of silently using a default."""
    names: set[str] = {k.upper() for k in os.environ}
    if env_file is not None and env_file.is_file():
        names |= {k.upper() for k in dotenv_values(env_file)}
    known = {_RISK_PREFIX + field.upper() for field in RiskLimits.model_fields}
    unknown = sorted(n for n in names if n.startswith(_RISK_PREFIX) and n not in known)
    if unknown:
        raise ValueError(
            f"unknown risk setting(s): {', '.join(unknown)}; valid: {', '.join(sorted(known))}"
        )


def load_settings(env_file: str | Path | None = ".env") -> Settings:
    """Load settings from the environment, plus ``env_file`` if it exists.

    Real environment variables take precedence over the file. Pass
    ``env_file=None`` to ignore files entirely (useful in tests).
    """
    path = Path(env_file) if env_file is not None else None
    _check_unknown_risk_vars(path)
    risk = RiskLimits(_env_file=path)
    return Settings(_env_file=path, risk=risk)
