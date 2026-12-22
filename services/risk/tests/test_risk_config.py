"""RISKSVC_* settings."""

from datetime import timedelta

import pytest
from pydantic import ValidationError

from risk.config import load_risk_settings


def test_defaults() -> None:
    config = load_risk_settings(env_file=None)
    assert config.max_intent_age == timedelta(seconds=30)
    assert config.max_bankroll_age == timedelta(minutes=5)
    assert config.reservation == timedelta(minutes=10)
    assert config.metrics_port == 9103


def test_environment_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RISKSVC_MAX_INTENT_AGE_SECONDS", "10")
    assert load_risk_settings(env_file=None).max_intent_age == timedelta(seconds=10)
    monkeypatch.setenv("RISKSVC_MAX_INTENT_AGE_SECONDS", "0")
    with pytest.raises(ValidationError):
        load_risk_settings(env_file=None)
