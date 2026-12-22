"""Execution service settings and start-up guards."""

import pytest
from pydantic import ValidationError

from execution.__main__ import main
from execution.config import load_execution_settings


def test_defaults_and_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    config = load_execution_settings(env_file=None)
    assert config.max_approval_age.total_seconds() == 30
    assert config.metrics_port == 9105
    monkeypatch.setenv("EXECUTION_GROUP_CONTRACTS_LIMIT", "50")
    assert load_execution_settings(env_file=None).group_contracts_limit == 50


def test_approvals_can_never_be_older_than_five_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXECUTION_MAX_APPROVAL_AGE_SECONDS", "301")
    with pytest.raises(ValidationError):
        load_execution_settings(env_file=None)


@pytest.mark.parametrize("mode", ["live", "backtest"])
def test_it_refuses_to_run_in_other_modes(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "MODE": mode,
        "KALSHI_ENV": "prod",
        "KALSHI_KEY_ID": "x",
        "KALSHI_PRIVATE_KEY_PATH": "x.pem",
    }.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(SystemExit, match="not supported yet"):
        main(["run"])
