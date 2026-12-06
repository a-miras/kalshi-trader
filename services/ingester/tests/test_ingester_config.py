"""Ingester settings and command line."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from ingester.__main__ import main
from ingester.config import IngesterSettings, load_ingester_settings


def test_defaults() -> None:
    settings = IngesterSettings.model_validate({})
    assert settings.series == ("KXHIGHNY",)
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
