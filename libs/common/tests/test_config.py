"""Settings loading, risk limit defaults, and safety validation."""

import os
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from common.config import RiskLimits, Settings, load_settings
from common.enums import KalshiEnv, Mode
from common.money import Money, Price


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove any real settings from the process environment for each test."""
    names = {name.upper() for name in Settings.model_fields}
    for key in list(os.environ):
        if key.upper() in names or key.upper().startswith("RISK_"):
            monkeypatch.delenv(key)


def test_defaults_are_safe() -> None:
    s = load_settings(env_file=None)
    assert s.mode is Mode.PAPER
    assert s.kalshi_env is KalshiEnv.DEMO
    assert s.kalshi_rest_url == "https://external-api.demo.kalshi.co/trade-api/v2"
    assert s.kalshi_ws_url == "wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2"
    assert s.llm_daily_budget_usd == Money("1.50")
    assert s.dashboard_public_demo is False


def test_risk_defaults_match_readme_table() -> None:
    r = load_settings(env_file=None).risk
    assert r.max_order_cost == Money("10")
    assert r.max_market_exposure == Money("25")
    assert r.max_event_exposure == Money("50")
    assert r.max_category_exposure == Decimal("0.40")
    assert r.max_total_exposure == Decimal("0.70")
    assert r.max_daily_loss == Decimal("0.05")
    assert r.max_drawdown == Decimal("0.20")
    assert r.max_orders_per_minute == 30
    assert r.min_edge == Money("0.03")
    assert r.low_price_threshold == Price("0.10")
    assert r.low_price_extra_margin == Money("0.03")
    assert r.max_book_age == timedelta(seconds=5)
    assert r.kelly_fraction == Decimal("0.25")


def test_reads_environment_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODE", "backtest")
    monkeypatch.setenv("LLM_DAILY_BUDGET_USD", "0.75")
    monkeypatch.setenv("RISK_MAX_ORDER_COST", "5")
    monkeypatch.setenv("RISK_MAX_BOOK_AGE", "2")
    s = load_settings(env_file=None)
    assert s.mode is Mode.BACKTEST
    assert s.llm_daily_budget_usd == Money("0.75")
    assert s.risk.max_order_cost == Money("5")
    assert s.risk.max_book_age == timedelta(seconds=2)


def test_reads_env_file_and_environment_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "MODE=backtest\nRISK_KELLY_FRACTION=0.1\nANTHROPIC_API_KEY=\nPOSTGRES_USER=ignored\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MODE", "paper")
    s = load_settings(env_file)
    assert s.mode is Mode.PAPER
    assert s.risk.kelly_fraction == Decimal("0.1")
    assert s.anthropic_api_key is None  # blank means unset


def test_missing_env_file_is_fine(tmp_path: Path) -> None:
    assert load_settings(tmp_path / "does-not-exist.env").mode is Mode.PAPER


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MODE", "papr"),
        ("KALSHI_ENV", "production"),
        ("LLM_DAILY_BUDGET_USD", "-1"),
        ("LLM_DAILY_BUDGET_USD", "1.123456"),
        ("RISK_MAX_ORDER_COST", "0"),
        ("RISK_MAX_ORDER_COST", "-5"),
        ("RISK_KELLY_FRACTION", "1.5"),
        ("RISK_KELLY_FRACTION", "0"),
        ("RISK_MAX_ORDERS_PER_MINUTE", "0"),
        ("RISK_MAX_BOOK_AGE", "0"),
        ("RISK_LOW_PRICE_THRESHOLD", "2"),
    ],
)
def test_rejects_invalid_values(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        load_settings(env_file=None)


def test_rejects_misspelled_risk_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RISK_MAX_ORDR_COST", "1000")
    with pytest.raises(ValueError, match="RISK_MAX_ORDR_COST"):
        load_settings(env_file=None)


def test_rejects_misspelled_risk_variable_in_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("RISK_KELLY=1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="RISK_KELLY"):
        load_settings(env_file)


def test_live_mode_requires_prod(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODE", "live")
    monkeypatch.setenv("KALSHI_ENV", "demo")
    with pytest.raises(ValidationError, match="MODE=live requires KALSHI_ENV=prod"):
        load_settings(env_file=None)


def test_demo_mode_requires_demo_exchange(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODE", "demo")
    monkeypatch.setenv("KALSHI_ENV", "prod")
    with pytest.raises(ValidationError, match="MODE=demo requires KALSHI_ENV=demo"):
        load_settings(env_file=None)


def test_order_placing_modes_require_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODE", "demo")
    with pytest.raises(ValidationError, match="KALSHI_KEY_ID"):
        load_settings(env_file=None)
    monkeypatch.setenv("KALSHI_KEY_ID", "abc")
    monkeypatch.setenv("KALSHI_PRIVATE_KEY_PATH", "secrets/demo.pem")
    s = load_settings(env_file=None)
    assert s.mode is Mode.DEMO
    assert s.kalshi_private_key_path == Path("secrets/demo.pem")


def test_prod_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KALSHI_ENV", "prod")
    s = load_settings(env_file=None)
    assert s.kalshi_rest_url == "https://external-api.kalshi.com/trade-api/v2"
    assert s.kalshi_ws_url == "wss://external-api-ws.kalshi.com/trade-api/ws/v2"


def test_secrets_are_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-a-real-key")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:hunter2@localhost/db")
    s = load_settings(env_file=None)
    assert "sk-test-not-a-real-key" not in repr(s)
    assert "hunter2" not in repr(s)
    assert s.anthropic_api_key is not None
    assert s.anthropic_api_key.get_secret_value() == "sk-test-not-a-real-key"


def test_settings_are_immutable() -> None:
    s = load_settings(env_file=None)
    with pytest.raises(ValidationError):
        s.mode = Mode.LIVE  # type: ignore[misc]


def test_risk_limits_standalone_reads_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RISK_MIN_EDGE", "0.05")
    assert RiskLimits().min_edge == Money("0.05")
