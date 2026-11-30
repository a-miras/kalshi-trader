"""The Phase 0 demo place-and-cancel script, against a mocked Kalshi (no network)."""

import asyncio
import json
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
import structlog
from tests.fake_kalshi.rest import FakeKalshiRest, no_sleep

from common.config import load_settings
from kalshi_client import demo_place_cancel
from kalshi_client.demo_place_cancel import (
    DEMO_REST_URL,
    DemoScriptError,
    _client_for_demo,
    place_and_cancel,
)


def test_place_then_cancel_round_trip() -> None:
    fake = FakeKalshiRest(lag_reads=1)  # Kalshi's reads can lag: first lookup 404s

    async def scenario() -> dict[str, object]:
        async with fake.client() as client:
            return await place_and_cancel(client, sleep=no_sleep, client_order_id=uuid.UUID(int=1))

    summary = asyncio.run(scenario())
    # Skipped CHEAP (ask $0.01 would cross) and SHARD1 (no balance on exchange shard 1).
    assert summary["market"] == "KXTEST-1"
    assert summary["exchange_index"] == 0
    assert summary["status_after_place"] == "resting"
    assert summary["status_after_cancel"] == "canceled"
    assert summary["filled_count"] == "0.00"
    assert summary["placed"] == {
        "side": "bid",
        "price": "0.0100",
        "count": "1.00",
        "post_only": True,
    }

    paths = [(r.method, r.url.path.removeprefix("/trade-api/v2")) for r in fake.requests]
    create = paths.index(("POST", "/portfolio/events/orders"))
    cancel = paths.index(("DELETE", "/portfolio/events/orders/ord-1"))
    assert create < cancel
    body = json.loads(fake.requests[create].content)
    assert body["post_only"] is True and body["time_in_force"] == "good_till_canceled"
    assert body["exchange_index"] == 0  # routed to the funded shard explicitly


def test_explicit_ticker(fake_ticker: str = "KXCHOSEN") -> None:
    fake = FakeKalshiRest()

    async def scenario() -> dict[str, object]:
        async with fake.client() as client:
            return await place_and_cancel(client, ticker=fake_ticker, sleep=no_sleep)

    assert asyncio.run(scenario())["market"] == fake_ticker


def test_explicit_ticker_on_unfunded_shard_is_refused() -> None:
    fake = FakeKalshiRest()

    async def scenario() -> None:
        async with fake.client() as client:
            with pytest.raises(DemoScriptError, match="exchange shard 1"):
                await place_and_cancel(client, ticker="SHARD1-X", sleep=no_sleep)

    asyncio.run(scenario())
    assert not any(r.method == "POST" for r in fake.requests)  # no order attempted


def test_cancels_even_if_status_check_fails() -> None:
    fake = FakeKalshiRest(lag_reads=100)  # order never becomes visible

    async def scenario() -> None:
        async with fake.client() as client:
            with pytest.raises(DemoScriptError, match="did not reach resting"):
                await place_and_cancel(client, sleep=no_sleep)

    asyncio.run(scenario())
    assert any(r.method == "DELETE" for r in fake.requests)  # still canceled


def _settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **env: str) -> None:
    for key in ("MODE", "KALSHI_ENV", "KALSHI_KEY_ID", "KALSHI_PRIVATE_KEY_PATH"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)


def test_refuses_production(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _settings(monkeypatch, tmp_path, KALSHI_ENV="prod", KALSHI_KEY_ID="k",
              KALSHI_PRIVATE_KEY_PATH=str(tmp_path / "k.pem"))  # fmt: skip
    with pytest.raises(DemoScriptError, match="only runs on demo"):
        _client_for_demo(load_settings(env_file=None))


def test_requires_a_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _settings(monkeypatch, tmp_path, KALSHI_ENV="demo")
    with pytest.raises(DemoScriptError, match="KALSHI_KEY_ID"):
        _client_for_demo(load_settings(env_file=None))


def test_demo_url_is_hard_coded() -> None:
    assert DEMO_REST_URL == "https://external-api.demo.kalshi.co/trade-api/v2"


@pytest.fixture
def restore_logging() -> Iterator[None]:
    # main() configures logging globally (pointing at pytest's captured stderr);
    # reset it so later tests don't write to a closed stream.
    yield
    structlog.reset_defaults()
    structlog.contextvars.clear_contextvars()


@pytest.mark.usefixtures("restore_logging")
def test_main_reports_missing_key_file_cleanly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _settings(monkeypatch, tmp_path, KALSHI_ENV="demo", KALSHI_KEY_ID="k",
              KALSHI_PRIVATE_KEY_PATH=str(tmp_path / "missing.pem"))  # fmt: skip
    monkeypatch.setattr(demo_place_cancel, "load_settings", lambda: load_settings(env_file=None))
    assert demo_place_cancel.main([]) == 1
    assert "FAILED" in capsys.readouterr().err
