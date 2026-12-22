"""Strategy service settings."""

import pytest
from pydantic import ValidationError

from common.money import Money
from strategy.config import load_strategy_settings


def test_defaults_and_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("STRATEGY_TAKE_EDGE", "STRATEGY_EXIT_EDGE", "STRATEGY_METRICS_PORT"):
        monkeypatch.delenv(name, raising=False)
    config = load_strategy_settings(env_file=None)
    assert (config.take_edge, config.exit_edge) == (Money("0.06"), Money("0.03"))
    assert config.metrics_port == 9104
    monkeypatch.setenv("STRATEGY_TAKE_EDGE", "0.08")
    assert load_strategy_settings(env_file=None).take_edge == Money("0.08")


def test_bad_values_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STRATEGY_RETRY_SECONDS", "0")
    with pytest.raises(ValidationError):
        load_strategy_settings(env_file=None)
