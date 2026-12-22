"""Signals settings, read from ``SIGNALS_*`` environment variables (and ``.env``).

The NWS User-Agent comes from the shared ``NWS_USER_AGENT`` setting in
:mod:`common.config`.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

from cronsim import CronSim, CronSimError
from pydantic import Field, PositiveFloat, PositiveInt, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from weather.cities import BY_STATION

__all__ = ["DEFAULT_STATIONS", "SignalsSettings", "load_signals_settings"]

DEFAULT_STATIONS = tuple(BY_STATION)
"""The stations Kalshi's original daily-high series settle on: New York (Central
Park), Chicago (Midway), Miami, Austin, Los Angeles, Denver and Philadelphia."""

_STATION_ID = re.compile(r"^[A-Z0-9]{3,5}$")
_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


class SignalsSettings(BaseSettings):
    """What to fetch and how often. Schedules are cron expressions in UTC."""

    model_config = SettingsConfigDict(
        env_prefix="SIGNALS_", extra="ignore", frozen=True, validate_default=True
    )

    stations: Annotated[tuple[str, ...], NoDecode] = DEFAULT_STATIONS
    """NWS station ids (ICAO), comma separated in the environment."""
    gridpoint_schedule: str = "*/30 * * * *"
    hourly_schedule: str = "*/30 * * * *"
    observation_schedule: str = "*/10 * * * *"
    nbm_schedule: str = "*/10 * * * *"
    """How often to look for a new NBM run. There are four a day."""
    final_high_schedule: str = "20 * * * *"
    observation_lookback_hours: Annotated[float, Field(gt=0, le=168)] = 3.0
    """How far back the first observation fetch for a station reaches. Later fetches
    start just before the newest stored observation (NWS keeps 7 days)."""
    nws_base_url: str = "https://api.weather.gov"
    request_timeout: PositiveFloat = 30.0
    fetch_timeout: PositiveFloat = 300.0
    """A whole provider run (every station) is abandoned after this long."""
    station_refresh_hours: PositiveFloat = 24.0
    """How often a station's forecast gridpoint is looked up again (NWS says it can change)."""
    heartbeat_interval: PositiveFloat = 30.0
    metrics_port: Annotated[int, Field(ge=0, le=65535)] = 9102
    """Prometheus metrics port; 0 turns the metrics server off."""
    stream_maxlen: PositiveInt = 20_000
    """Approximate cap on the ``sig.raw`` Redis stream. The table is the record."""

    @field_validator("stations", mode="before")
    @classmethod
    def _split(cls, value: Any) -> Any:
        if isinstance(value, str):
            return tuple(part.strip().upper() for part in value.split(",") if part.strip())
        return value

    @field_validator("stations")
    @classmethod
    def _valid_stations(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value:
            raise ValueError("at least one station is required")
        for station in value:
            if not _STATION_ID.match(station):
                raise ValueError(f"not an NWS station id: {station!r}")
        return tuple(dict.fromkeys(value))

    @field_validator(
        "gridpoint_schedule",
        "hourly_schedule",
        "observation_schedule",
        "nbm_schedule",
        "final_high_schedule",
    )
    @classmethod
    def _valid_cron(cls, value: str) -> str:
        try:
            CronSim(value, _EPOCH)
        except CronSimError as exc:
            raise ValueError(f"not a cron expression: {value!r} ({exc})") from exc
        return value

    @property
    def observation_lookback(self) -> timedelta:
        return timedelta(hours=self.observation_lookback_hours)

    @property
    def station_refresh(self) -> timedelta:
        return timedelta(hours=self.station_refresh_hours)


def load_signals_settings(env_file: str | Path | None = ".env") -> SignalsSettings:
    """Load from the environment plus ``env_file`` if it exists (None ignores files)."""
    path = Path(env_file) if env_file is not None else None
    return SignalsSettings(_env_file=path)
