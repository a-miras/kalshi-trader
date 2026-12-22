from pathlib import Path

import pytest
from pydantic import ValidationError

from common.config import Settings
from common.enums import KalshiEnv, Mode
from common.money import Money
from portfolio.config import load_portfolio_settings, price_source


def test_defaults_follow_the_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PORTFOLIO_PAPER_STARTING_CASH", raising=False)
    config = load_portfolio_settings(env_file=None)
    assert config.paper_starting_cash == Money(1000)
    assert config.refresh_interval == 30


@pytest.mark.parametrize(
    ("name", "value"), [("PAPER_STARTING_CASH", "0"), ("REFRESH_INTERVAL", "61")]
)
def test_unsafe_values_are_refused(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    monkeypatch.setenv(f"PORTFOLIO_{name}", value)
    with pytest.raises(ValidationError):
        load_portfolio_settings(env_file=None)


def test_results_come_from_where_the_prices_do(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("INGESTER_KALSHI_ENV", raising=False)
    env = tmp_path / ".env"
    env.write_text("INGESTER_KALSHI_ENV=prod\n")
    paper = Settings(mode=Mode.PAPER, kalshi_env=KalshiEnv.DEMO)
    assert price_source(paper, env) is KalshiEnv.PROD
    assert price_source(paper, None) is KalshiEnv.DEMO
    demo = Settings(
        mode=Mode.DEMO,
        kalshi_env=KalshiEnv.DEMO,
        kalshi_key_id="k",
        kalshi_private_key_path=tmp_path / "key.pem",
    )
    assert price_source(demo, env) is KalshiEnv.DEMO
