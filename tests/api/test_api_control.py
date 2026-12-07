"""Kill switch, settings and audit log against a real database and Redis."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from redis import Redis as SyncRedis
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from common.bus import decode_entry
from common.db.models import AuditLogRow, BotStateRow
from common.enums import Mode, Stream
from common.events import Alert
from tests.api.conftest import NOW, Api, ApiFactory

pytestmark = pytest.mark.integration


def _alerts(api: Api) -> list[Alert]:
    redis = SyncRedis.from_url(api.redis_url)
    entries: Any = redis.xrange(Stream.SYS_ALERTS.value)
    redis.close()
    return [decode_entry(fields).payload for _, fields in entries]


def test_trading_starts_disabled_in_every_mode(authed: Api) -> None:
    states = authed.client.get("/bot-state").json()
    assert [(s["mode"], s["trading_enabled"]) for s in states] == [
        ("paper", False),
        ("demo", False),
        ("live", False),
    ]


def test_trip_then_resume(authed: Api) -> None:
    body = {"mode": "paper", "reason": "ok to trade", "confirm": True}
    resumed = authed.client.post("/kill-switch/resume", json=body)
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["trading_enabled"] is True

    authed.clock[0] = NOW + timedelta(minutes=5)
    tripped = authed.client.post("/kill-switch", json={"mode": "paper", "reason": "looks wrong"})
    assert tripped.status_code == 200
    state = tripped.json()
    assert state["trading_enabled"] is False
    assert state["reason"] == "looks wrong"
    assert state["tripped_at"].startswith("2026-12-07T15:05:00")
    assert state["updated_by"] == "dashboard"

    with Session(authed.db.engine) as session:
        row = session.get(BotStateRow, Mode.PAPER)
        assert row is not None and row.trading_enabled is False
        audit = session.scalars(select(AuditLogRow).order_by(AuditLogRow.id)).all()
    assert [a.action for a in audit] == ["kill_switch.resume", "kill_switch.trip"]
    assert audit[1].details == {"trading_enabled": False, "reason": "looks wrong"}
    assert audit[1].mode is Mode.PAPER and audit[1].correlation_id is not None

    alerts = _alerts(authed)
    assert [a.severity.value for a in alerts] == ["warning", "critical"]
    assert alerts[1].title == "Trading stopped (paper)"

    log = authed.client.get("/audit-log").json()
    assert [entry["action"] for entry in log] == ["kill_switch.trip", "kill_switch.resume"]


def test_trip_only_touches_its_own_mode(authed: Api) -> None:
    for mode in ("paper", "live"):
        body = {"mode": mode, "reason": "go now", "confirm": True}
        assert authed.client.post("/kill-switch/resume", json=body).status_code == 200
    authed.client.post("/kill-switch", json={"mode": "live"})
    states = {s["mode"]: s["trading_enabled"] for s in authed.client.get("/bot-state").json()}
    assert states == {"paper": True, "demo": False, "live": False}


def test_trip_works_without_a_reason_and_when_already_off(authed: Api) -> None:
    for _ in range(2):
        response = authed.client.post("/kill-switch", json={"mode": "demo"})
        assert response.status_code == 200
        assert response.json()["reason"] == "stopped from the dashboard"


@pytest.mark.parametrize(
    "body",
    [
        {"mode": "paper", "reason": "go"},  # no confirm
        {"mode": "paper", "reason": "go", "confirm": False},
        {"mode": "paper", "confirm": True},  # no reason
        {"mode": "backtest", "reason": "go", "confirm": True},
    ],
)
def test_resume_must_be_deliberate(authed: Api, body: dict[str, object]) -> None:
    assert authed.client.post("/kill-switch/resume", json=body).status_code == 422
    with Session(authed.db.engine) as session:
        enabled = "SELECT count(*) FROM bot_state WHERE trading_enabled"
        assert session.scalar(text(enabled)) == 0
        assert session.scalar(text("SELECT count(*) FROM audit_log")) == 0


def test_public_demo_cannot_use_the_kill_switch(api_factory: ApiFactory) -> None:
    api = api_factory(public_demo=True)
    api.login()
    assert api.client.post("/kill-switch", json={"mode": "paper"}).status_code == 403
    body = {"mode": "paper", "reason": "go now", "confirm": True}
    assert api.client.post("/kill-switch/resume", json=body).status_code == 403
    with Session(api.db.engine) as session:
        assert session.scalar(text("SELECT count(*) FROM audit_log")) == 0


def test_settings_show_limits_but_no_secrets(authed: Api) -> None:
    response = authed.client.get("/settings")
    assert response.status_code == 200
    settings = response.json()
    assert settings["mode"] == "paper"
    assert settings["risk"]["max_order_cost"] == "10.0000"
    assert settings["risk"]["kelly_fraction"] == "0.25"
    text_ = response.text.lower()
    for word in ("password", "secret", "key_id", "database_url", "api_key"):
        assert word not in text_
