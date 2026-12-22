"""Ingester settings and command line."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from common.config import Settings
from common.enums import KalshiEnv, Mode
from ingester.__main__ import main
from ingester.config import IngesterSettings, load_ingester_settings


def test_defaults() -> None:
    settings = IngesterSettings.model_validate({})
    assert len(settings.series) == 7 and settings.series[0] == "KXHIGHNY"
    assert settings.kalshi_env is None
    assert settings.metrics_port == 9101


def test_series_from_env_are_split_and_deduplicated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("INGESTER_SERIES", " KXHIGHNY, KXHIGHCHI ,KXHIGHNY,")
    monkeypatch.setenv("INGESTER_SNAPSHOT_INTERVAL", "15")
    settings = load_ingester_settings(tmp_path / "missing.env")
    assert settings.series == ("KXHIGHNY", "KXHIGHCHI")
    assert settings.snapshot_interval == 15.0


def test_env_file_is_read(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("INGESTER_SERIES=KXHIGHMIA\nINGESTER_METRICS_PORT=0\n")
    settings = load_ingester_settings(env)
    assert settings.series == ("KXHIGHMIA",) and settings.metrics_port == 0


@pytest.mark.parametrize(
    ("field", "value"),
    [("series", ""), ("snapshot_interval", "0"), ("metrics_port", "70000")],
)
def test_invalid_values_are_rejected(field: str, value: str) -> None:
    with pytest.raises(ValidationError):
        IngesterSettings.model_validate({field: value})


def test_sync_without_database_url_exits_with_a_clear_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(SystemExit, match="DATABASE_URL is not set"):
        main(["sync"])


OWN_KEY = {
    "kalshi_env": "prod",
    "kalshi_key_id": "prod-key",
    "kalshi_private_key_path": "./secrets/prod.pem",
}
SHARED = {"kalshi_key_id": "demo-key", "kalshi_private_key_path": "./secrets/demo.pem"}


def _settings(**values: str) -> Settings:
    return Settings.model_validate({**SHARED, **values})


def test_the_ingester_can_read_production_while_the_rest_uses_demo() -> None:
    shared = _settings(mode="paper")
    own = IngesterSettings.model_validate(OWN_KEY).apply_to(shared)
    assert (own.kalshi_env, own.kalshi_key_id) == (KalshiEnv.PROD, "prod-key")
    assert own.kalshi_private_key_path == Path("./secrets/prod.pem")
    assert "external-api-ws.kalshi.com" in own.kalshi_ws_url
    assert (shared.kalshi_env, shared.kalshi_key_id) == (KalshiEnv.DEMO, "demo-key")


def test_without_its_own_exchange_the_shared_settings_apply() -> None:
    blank = IngesterSettings.model_validate(dict.fromkeys(OWN_KEY, ""))
    shared = _settings()
    assert blank.apply_to(shared) is shared


@pytest.mark.parametrize("missing", list(OWN_KEY))
def test_a_partly_set_exchange_is_refused(missing: str) -> None:
    with pytest.raises(ValidationError, match="or none of them"):
        IngesterSettings.model_validate({**OWN_KEY, missing: ""})


def test_real_orders_need_prices_from_the_same_exchange() -> None:
    demo_trading = _settings(mode="demo")
    with pytest.raises(ValueError, match="trades on demo"):
        IngesterSettings.model_validate(OWN_KEY).apply_to(demo_trading)
    live = _settings(mode="live", kalshi_env="prod")
    assert live.mode is Mode.LIVE
    with pytest.raises(ValueError, match="trades on prod"):
        IngesterSettings.model_validate({**OWN_KEY, "kalshi_env": "demo"}).apply_to(live)
