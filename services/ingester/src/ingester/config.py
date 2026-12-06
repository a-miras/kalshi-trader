"""Ingester settings, read from ``INGESTER_*`` environment variables (and ``.env``)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

from pydantic import Field, PositiveFloat, PositiveInt, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

__all__ = ["IngesterSettings", "load_ingester_settings"]


class IngesterSettings(BaseSettings):
    """What to ingest and how often. All intervals are in seconds."""

    model_config = SettingsConfigDict(
        env_prefix="INGESTER_", extra="ignore", frozen=True, validate_default=True
    )

    series: Annotated[tuple[str, ...], NoDecode] = ("KXHIGHNY",)
    """Series tickers to follow, comma separated in the environment."""
    snapshot_interval: PositiveFloat = 60.0
    """How often every synced book is stored in ``orderbook_snapshots``. Books are
    also stored whenever a fresh exchange snapshot arrives."""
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
