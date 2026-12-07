"""API settings, read from ``API_*`` environment variables (and ``.env``)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

from pydantic import Field, PositiveInt, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

__all__ = ["MIN_SECRET_LENGTH", "ApiSettings", "load_api_settings"]

MIN_SECRET_LENGTH = 32
"""The session signing key must be at least this many characters."""


class ApiSettings(BaseSettings):
    """How the API listens and how it checks who you are.

    ``API_PASSWORD`` and ``API_SESSION_SECRET`` have no defaults: the API refuses
    to start without them, so it is never accidentally left open.
    """

    model_config = SettingsConfigDict(
        env_prefix="API_", extra="ignore", frozen=True, validate_default=True
    )

    password: SecretStr
    """The single user's password for the dashboard login."""
    session_secret: SecretStr
    """Key that signs session cookies. A long random string; changing it logs everyone out."""
    session_hours: PositiveInt = 12
    """How long a login lasts."""
    cookie_secure: bool = False
    """Send the session cookie over HTTPS only. Turn on behind HTTPS (Caddy, WP1.10)."""
    allowed_origins: Annotated[tuple[str, ...], NoDecode] = (
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    )
    """Browser origins allowed to open the event WebSocket (comma separated)."""
    host: str = "127.0.0.1"
    port: Annotated[int, Field(ge=1, le=65535)] = 8000
    metrics_port: Annotated[int, Field(ge=0, le=65535)] = 9102
    """Prometheus metrics port; 0 turns the metrics server off."""

    @field_validator("password")
    @classmethod
    def _password_set(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value()) < 8:
            raise ValueError("must be at least 8 characters")
        return value

    @field_validator("session_secret")
    @classmethod
    def _secret_long(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value()) < MIN_SECRET_LENGTH:
            raise ValueError(f"must be at least {MIN_SECRET_LENGTH} characters")
        return value

    @field_validator("allowed_origins", mode="before")
    @classmethod
    def _split(cls, value: Any) -> Any:
        if isinstance(value, str):
            return tuple(part.strip().rstrip("/") for part in value.split(",") if part.strip())
        return value


def load_api_settings(env_file: str | Path | None = ".env") -> ApiSettings:
    """Load from the environment plus ``env_file`` if it exists (None ignores files)."""
    path = Path(env_file) if env_file is not None else None
    return ApiSettings(_env_file=path)
