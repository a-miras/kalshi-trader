"""Service settings, from ``ENGINE_*`` environment variables (and ``.env``)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from pydantic import Field, PositiveFloat
from pydantic_settings import BaseSettings, SettingsConfigDict

__all__ = ["EngineSettings", "load_engine_settings"]


class EngineSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ENGINE_", extra="ignore", frozen=True, validate_default=True
    )

    poll_interval: PositiveFloat = 15.0
    """Seconds between looking for new forecasts and new markets."""
    heartbeat_interval: PositiveFloat = 15.0
    metrics_port: Annotated[int, Field(ge=0, le=65535)] = 9107
    """Prometheus metrics port; 0 turns the metrics server off."""


def load_engine_settings(env_file: str | Path | None = ".env") -> EngineSettings:
    """Load from the environment plus ``env_file`` if it exists (None ignores files)."""
    return EngineSettings(_env_file=Path(env_file) if env_file is not None else None)
