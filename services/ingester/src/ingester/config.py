"""Ingester settings, read from ``INGESTER_*`` environment variables (and ``.env``)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

from pydantic import Field, PositiveFloat, PositiveInt, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from common.config import Settings
from common.enums import KalshiEnv, Mode

__all__ = ["IngesterSettings", "load_ingester_settings"]


class IngesterSettings(BaseSettings):
    """What to ingest and how often. All intervals are in seconds."""

    model_config = SettingsConfigDict(
        env_prefix="INGESTER_", extra="ignore", frozen=True, validate_default=True
    )

    series: Annotated[tuple[str, ...], NoDecode] = (
        "KXHIGHNY",
        "KXHIGHCHI",
        "KXHIGHMIA",
        "KXHIGHAUS",
        "KXHIGHLAX",
        "KXHIGHDEN",
        "KXHIGHPHIL",
    )
    """Series tickers to follow, comma separated in the environment. The default is
    Kalshi's daily-high markets for the cities in ``SIGNALS_STATIONS``."""
    kalshi_env: KalshiEnv | None = None
    """Read market data from this exchange instead of ``KALSHI_ENV``. Needs its own
    key, below: demo and production keys are separate."""
    kalshi_key_id: str | None = None
    kalshi_private_key_path: Path | None = None
    snapshot_interval: PositiveFloat = 60.0
    """How often every synced book is stored in ``orderbook_snapshots``. Books are
    also stored whenever a fresh exchange snapshot arrives."""
    flush_interval: PositiveFloat = 1.0
    """How often recorded book changes are written. A crash can lose this much."""
    book_stream_maxlen: PositiveInt = 20_000
    """About how many whole books ``md.books`` keeps in Redis, at roughly 3 KB each.
    Consumers only read new ones, and the database holds the history."""
    catalog_refresh_interval: PositiveFloat = 600.0
    """How often to re-sync events and markets (new daily markets appear)."""
    verify_interval: PositiveFloat = 30.0
    """How often to compare one local book with a REST snapshot."""
    verify_retry_delay: PositiveFloat = 2.0
    """REST and the WebSocket aren't atomic: a mismatch is re-checked after this delay
    before it counts."""
    heartbeat_interval: PositiveFloat = 10.0
    metrics_port: Annotated[int, Field(ge=0, le=65535)] = 9101
    """Prometheus metrics port; 0 turns the metrics server off."""
    max_markets: PositiveInt = 500
    """Safety cap on how many markets one ingester subscribes to."""

    @field_validator("kalshi_env", "kalshi_key_id", "kalshi_private_key_path", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: Any) -> Any:
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def _own_exchange_needs_own_key(self) -> IngesterSettings:
        own = (self.kalshi_env, self.kalshi_key_id, self.kalshi_private_key_path)
        if any(v is not None for v in own) and None in own:
            raise ValueError(
                "set all of INGESTER_KALSHI_ENV, INGESTER_KALSHI_KEY_ID and "
                "INGESTER_KALSHI_PRIVATE_KEY_PATH, or none of them"
            )
        return self

    def apply_to(self, settings: Settings) -> Settings:
        """The shared settings, pointed at the ingester's own exchange if it has one.

        Only paper mode may mix exchanges. In demo and live mode orders go to a real
        exchange, so prices must come from that same exchange.
        """
        if self.kalshi_env is None:
            return settings
        if settings.mode in (Mode.DEMO, Mode.LIVE) and self.kalshi_env != settings.kalshi_env:
            raise ValueError(
                f"MODE={settings.mode} trades on {settings.kalshi_env}, so "
                f"INGESTER_KALSHI_ENV can't be {self.kalshi_env}"
            )
        return settings.model_copy(
            update={
                "kalshi_env": self.kalshi_env,
                "kalshi_key_id": self.kalshi_key_id,
                "kalshi_private_key_path": self.kalshi_private_key_path,
            }
        )

    @field_validator("series", mode="before")
    @classmethod
    def _split(cls, value: Any) -> Any:
        if isinstance(value, str):
            return tuple(part.strip() for part in value.split(",") if part.strip())
        return value

    @field_validator("series")
    @classmethod
    def _not_empty(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise ValueError("at least one series ticker is required")
        return tuple(dict.fromkeys(value))


def load_ingester_settings(env_file: str | Path | None = ".env") -> IngesterSettings:
    """Load from the environment plus ``env_file`` if it exists (None ignores files)."""
    path = Path(env_file) if env_file is not None else None
    return IngesterSettings(_env_file=path)
