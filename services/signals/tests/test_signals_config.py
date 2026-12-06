"""Signals settings and the command line."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from signals.__main__ import PRODUCTS, has_contact, main
from signals.config import DEFAULT_STATIONS, SignalsSettings, load_signals_settings


def test_defaults() -> None:
    settings = SignalsSettings.model_validate({})
    assert settings.stations == DEFAULT_STATIONS
    assert settings.stations[0] == "KNYC"
    assert settings.observation_schedule == "*/10 * * * *"
    assert settings.metrics_port == 9102
    assert PRODUCTS == ("gridpoint_forecast", "hourly_forecast", "observation")


def test_stations_from_env_are_split_uppercased_and_deduplicated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SIGNALS_STATIONS", " knyc, KMDW ,KNYC,")
    settings = load_signals_settings(tmp_path / "missing.env")
    assert settings.stations == ("KNYC", "KMDW")


def test_env_file_is_read(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("SIGNALS_STATIONS=KMIA\nSIGNALS_OBSERVATION_SCHEDULE=*/5 * * * *\n")
    settings = load_signals_settings(env)
    assert settings.stations == ("KMIA",)
    assert settings.observation_schedule == "*/5 * * * *"


@pytest.mark.parametrize(
    "values",
    [
        {"stations": ""},
        {"stations": "KNYC,NOT A STATION"},
        {"gridpoint_schedule": "every half hour"},
        {"observation_lookback_hours": 0},
    ],
)
def test_bad_settings_are_rejected(values: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SignalsSettings.model_validate(values)


def test_command_line_requires_a_command() -> None:
    with pytest.raises(SystemExit):
        main([])


@pytest.mark.parametrize(
    "agent",
    [
        "kalshi-trader (angel@example.org)",
        "kalshi-trader (someone+nws@mail.example.co.uk)",
        "(myweatherapp.com, contact@myweatherapp.com)",
        "kalshi-trader (https://github.com/someone)",
        "kalshi-trader (myweatherapp.com)",
    ],
)
def test_user_agents_with_a_contact(agent: str) -> None:
    assert has_contact(agent)


@pytest.mark.parametrize(
    "agent",
    [
        "kalshi-trader",
        "kalshi-trader (your-contact@example.com)",
        "kalshi-trader (Angel)",
        "kalshi-trader (contact: none)",
        "@",
    ],
)
def test_user_agents_without_a_contact(agent: str) -> None:
    assert not has_contact(agent)
