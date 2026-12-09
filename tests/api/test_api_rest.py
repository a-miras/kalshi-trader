"""The API against a real database and Redis: auth, data endpoints, overview, status."""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Literal

import pytest
from redis import Redis as SyncRedis

from common.bus import ENTRY_FIELD
from common.enums import Mode, Source, Stream
from common.events import Heartbeat, encode, new_envelope
from tests.api.conftest import NOW, PASSWORD, Api, ApiFactory
from tests.api.seed import OTHER, TICKER, seed

pytestmark = pytest.mark.integration

PROTECTED_GETS = [
    "/overview",
    "/status",
    "/markets",
    f"/markets/{TICKER}",
    "/signals",
    "/predictions",
    "/decisions",
    "/orders",
    "/fills",
    "/positions",
    "/settlements",
    "/pnl/daily",
    "/bot-state",
    "/settings",
    "/audit-log",
]


# ===================================================================== auth


def test_health_is_public(api: Api) -> None:
    response = api.client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": True, "redis": True}


@pytest.mark.parametrize("path", PROTECTED_GETS)
def test_every_data_route_needs_a_session(api: Api, path: str) -> None:
    assert api.client.get(path).status_code == 401
    bad = {"Authorization": "Bearer 9999999999.nonce.forged"}
    assert api.client.get(path, headers=bad).status_code == 401


def test_writes_need_a_session(api: Api) -> None:
    assert api.client.post("/kill-switch", json={"mode": "paper"}).status_code == 401
    body = {"mode": "paper", "reason": "ok now", "confirm": True}
    assert api.client.post("/kill-switch/resume", json=body).status_code == 401


def test_login_sets_a_cookie_and_session_reports_it(api: Api) -> None:
    assert api.client.get("/auth/session").json() == {"authenticated": False, "expires_at": None}
    assert api.client.post("/auth/login", json={"password": "nope"}).status_code == 401
    response = api.client.post("/auth/login", json={"password": PASSWORD})
    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie
    assert api.client.get("/auth/session").json()["authenticated"] is True
    assert api.client.get("/overview").status_code == 200

    api.client.post("/auth/logout")
    assert api.client.get("/overview").status_code == 401


def test_bearer_token_works_without_cookie(api: Api) -> None:
    token = api.login()
    api.client.cookies.clear()
    assert api.client.get("/overview").status_code == 401
    response = api.client.get("/overview", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200


def test_sessions_expire(api: Api) -> None:
    api.login()
    api.clock[0] = NOW + timedelta(hours=12)
    assert api.client.get("/overview").status_code == 401


def test_repeated_wrong_passwords_are_throttled(api: Api) -> None:
    for _ in range(10):
        assert api.client.post("/auth/login", json={"password": "wrong"}).status_code == 401
    response = api.client.post("/auth/login", json={"password": PASSWORD})
    assert response.status_code == 429
    api.clock[0] = NOW + timedelta(minutes=6)
    assert api.client.post("/auth/login", json={"password": PASSWORD}).status_code == 200


# ===================================================================== data


def _get(api: Api, path: str, **params: Any) -> Any:
    response = api.client.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_markets_and_market_detail_with_latest_book(authed: Api) -> None:
    seed(authed.db, NOW)
    markets = _get(authed, "/markets")
    assert [m["ticker"] for m in markets] == [OTHER, TICKER]  # soonest close first
    assert [m["ticker"] for m in _get(authed, "/markets", status="open")] == [TICKER]
    assert _get(authed, "/markets", series="NOPE") == []

    detail = _get(authed, f"/markets/{TICKER}")
    assert detail["rules_primary"].startswith("Settles")
    book = detail["book"]
    assert book["seq"] == 2  # the newest snapshot
    assert book["best_yes_bid"] == "0.4200"
    assert book["yes_bids"] == [{"price": "0.4200", "count": "10.00"}]
    assert _get(authed, f"/markets/{OTHER}")["book"] is None
    assert authed.client.get("/markets/NOPE").status_code == 404


def test_signals_newest_first_with_filters(authed: Api) -> None:
    seed(authed.db, NOW)
    signals = _get(authed, "/signals")
    assert [s["name"] for s in signals] == ["observation", "hourly_forecast", "hourly_forecast"]
    assert signals[0]["values"] == {"temperature_f": 44}
    assert len(_get(authed, "/signals", name="hourly_forecast", subject="KNYC")) == 2
    assert _get(authed, "/signals", provider="other") == []


def test_trading_tables_default_to_the_configured_mode(authed: Api) -> None:
    seed(authed.db, NOW, paper_trades=3, live_trades=2)
    assert len(_get(authed, "/decisions")) == 4  # 3 trades + 1 skip, paper only
    assert len(_get(authed, "/decisions", mode="live")) == 3
    assert len(_get(authed, "/orders")) == 3
    fills = _get(authed, "/fills")
    assert [f["fill_id"] for f in fills] == ["paper-fill-1", "paper-fill-2"]
    assert fills[0]["price"] == "0.4500" and fills[0]["fee"] == "0.0175"
    assert fills[0]["count"] == "2.00"
    assert [f["fill_id"] for f in _get(authed, "/fills", mode="live")] == ["live-fill-1"]


def test_filters_and_paging(authed: Api) -> None:
    seed(authed.db, NOW, paper_trades=4)
    skips = _get(authed, "/decisions", outcome="skip")
    assert [d["reason"] for d in skips] == ["edge below margin"]

    first = _get(authed, "/decisions", limit=2)
    rest = _get(authed, "/decisions", limit=10, before=first[-1]["decided_at"])
    ids = [d["decision_id"] for d in first + rest]
    assert len(ids) == 5 and len(set(ids)) == 5

    open_orders = _get(authed, "/orders", status=["submitted", "resting"])
    assert [o["status"] for o in open_orders] == ["resting"]
    assert _get(authed, "/fills", market=OTHER) == []
    assert authed.client.get("/fills", params={"limit": 0}).status_code == 422
    assert authed.client.get("/fills", params={"mode": "nope"}).status_code == 422


def test_positions_settlements_and_daily_pnl(authed: Api) -> None:
    seed(authed.db, NOW)
    positions = _get(authed, "/positions")
    assert [p["market_ticker"] for p in positions] == [TICKER]
    assert positions[0]["position"] == "4.00"
    assert len(_get(authed, "/positions", include_flat=True)) == 2

    settlements = _get(authed, "/settlements")
    assert settlements[0]["result"] == "no" and settlements[0]["realized_pnl"] == "-0.5000"

    pnl = _get(authed, "/pnl/daily")
    assert [p["day"] for p in pnl] == ["2026-12-05", "2026-12-06", "2026-12-07"]  # oldest first
    assert [p["day"] for p in _get(authed, "/pnl/daily", since="2026-12-06")] == [
        "2026-12-06",
        "2026-12-07",
    ]
    assert [p["day"] for p in _get(authed, "/pnl/daily", limit=1)] == ["2026-12-07"]


# ===================================================================== overview and status


def test_overview_on_an_empty_database(authed: Api) -> None:
    overview = _get(authed, "/overview")
    assert overview["mode"] == "paper"
    assert overview["bot"]["trading_enabled"] is False  # no row: fails closed
    assert overview["latest_pnl"] is None
    assert overview["open_positions"] == 0
    assert overview["realized_pnl_total"] == "0.0000"


def test_overview_counts_today_in_the_mode(authed: Api) -> None:
    seed(authed.db, NOW, paper_trades=3, live_trades=2)
    overview = _get(authed, "/overview")
    assert overview["open_positions"] == 1
    assert overview["open_orders"] == 1
    assert overview["fills_today"] == 2
    assert overview["decisions_today"] == 4
    assert overview["trades_today"] == 3
    assert overview["latest_pnl"]["day"] == "2026-12-07"
    assert overview["latest_pnl"]["ending_equity"] == "100.5000"
    assert overview["realized_pnl_total"] == "0.7500"
    assert overview["fees_total"] == "0.0450"
    assert _get(authed, "/overview", mode="live")["fills_today"] == 1


def test_overview_of_another_configured_mode(api_factory: ApiFactory) -> None:
    api = api_factory(mode=Mode.LIVE)
    seed(api.db, NOW, paper_trades=3, live_trades=2)
    api.login()
    assert _get(api, "/overview")["mode"] == "live"
    assert len(_get(api, "/fills")) == 1


def test_status_reports_heartbeats_and_data_freshness(authed: Api) -> None:
    seed(authed.db, NOW)
    redis = SyncRedis.from_url(authed.redis_url)
    statuses: tuple[tuple[int, Literal["ok", "degraded"]], ...] = ((5, "ok"), (1, "degraded"))
    for minutes, status in statuses:
        beat = Heartbeat(
            service=Source.INGESTER, instance="ingester-1", started_at=NOW, status=status
        )
        envelope = new_envelope(
            beat, source=Source.INGESTER, mode=Mode.PAPER, ts=NOW - timedelta(minutes=minutes)
        )
        redis.xadd(Stream.SYS_HEARTBEATS.value, {ENTRY_FIELD: encode(envelope)})
    redis.close()

    status = _get(authed, "/status")
    assert len(status["heartbeats"]) == 1
    beat = status["heartbeats"][0]
    assert (beat["service"], beat["status"]) == ("ingester", "degraded")  # the latest one
    assert status["last_book_snapshot"].startswith("2026-12-07T14:59:00")
    assert status["last_signal"].startswith("2026-12-07T15:00:00")
    assert status["last_public_trade"] is None
    assert status["markets_open"] == 1
