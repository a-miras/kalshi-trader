"""The live event WebSocket against a real Redis."""

from __future__ import annotations

import threading
import time
from datetime import timedelta
from uuid import UUID

import pytest
from redis import Redis as SyncRedis
from starlette.websockets import WebSocketDisconnect

from common.bus import ENTRY_FIELD
from common.enums import Action, AlertSeverity, Mode, Side, Source
from common.events import Alert, Envelope, Fill, Payload, decode, encode, new_envelope
from common.money import Count, Money, Price
from tests.api.conftest import NOW, ORIGIN, Api

pytestmark = pytest.mark.integration


def _fill(n: int) -> Fill:
    return Fill(
        fill_id=f"f-{n}",
        client_order_id=UUID("00000000-0000-4000-8000-000000000003"),
        exchange_order_id="ord-1",
        market_ticker="KXHIGHNY-26DEC07-B45.5",
        side=Side.YES,
        action=Action.BUY,
        price=Price("0.45"),
        count=Count(2),
        fee=Money("0.0175"),
        is_taker=False,
        exchange_ts=NOW,
    )


def _publish_later(api: Api, *events: tuple[Payload, Mode]) -> threading.Thread:
    """Publish events from another thread once the socket has started reading."""

    def run() -> None:
        time.sleep(0.5)
        redis = SyncRedis.from_url(api.redis_url)
        for payload, mode in events:
            envelope = new_envelope(payload, source=Source.EXECUTION, mode=mode, ts=NOW)
            redis.xadd(envelope.stream.value, {ENTRY_FIELD: encode(envelope)})
        redis.close()

    thread = threading.Thread(target=run)
    thread.start()
    return thread


def test_logged_in_client_gets_new_events_of_its_mode(authed: Api) -> None:
    # An event from before the connection is not replayed.
    old = new_envelope(_fill(0), source=Source.EXECUTION, mode=Mode.PAPER, ts=NOW)
    redis = SyncRedis.from_url(authed.redis_url)
    redis.xadd(old.stream.value, {ENTRY_FIELD: encode(old)})
    redis.close()

    with authed.client.websocket_connect("/ws/events", headers={"origin": ORIGIN}) as ws:
        thread = _publish_later(
            authed,
            (_fill(1), Mode.LIVE),  # other mode: dropped
            (_fill(2), Mode.PAPER),
            (Alert(severity=AlertSeverity.INFO, title="hello", message="hi"), Mode.PAPER),
        )
        first: Envelope[Fill] = decode(ws.receive_text())
        second = decode(ws.receive_text())
        thread.join()
    assert first.type == "fill" and first.payload.fill_id == "f-2"
    assert first.payload.price == Price("0.45")
    assert second.type == "alert"


def test_stream_selection(authed: Api) -> None:
    with authed.client.websocket_connect("/ws/events?stream=sys.alerts") as ws:
        thread = _publish_later(
            authed,
            (_fill(1), Mode.PAPER),
            (Alert(severity=AlertSeverity.INFO, title="only me", message="."), Mode.PAPER),
        )
        received = decode(ws.receive_text())
        thread.join()
    assert received.type == "alert"


def test_token_in_query_string(authed: Api) -> None:
    token = authed.login()
    authed.client.cookies.clear()
    with authed.client.websocket_connect(f"/ws/events?token={token}") as ws:
        thread = _publish_later(authed, (_fill(3), Mode.PAPER))
        assert decode(ws.receive_text()).payload.fill_id == "f-3"
        thread.join()


@pytest.mark.parametrize(
    ("path", "headers", "login"),
    [
        ("/ws/events", {}, False),  # not logged in
        ("/ws/events?token=1.2.3", {}, False),  # forged token
        ("/ws/events", {"origin": "https://evil.example"}, True),
        ("/ws/events?stream=nope", {}, True),
        ("/ws/events?mode=nope", {}, True),
    ],
)
def test_refused_connections(api: Api, path: str, headers: dict[str, str], login: bool) -> None:
    if login:
        api.login()
    with pytest.raises(WebSocketDisconnect), api.client.websocket_connect(path, headers=headers):
        pass


def test_expired_session_is_refused(authed: Api) -> None:
    authed.clock[0] = NOW + timedelta(hours=13)
    with pytest.raises(WebSocketDisconnect), authed.client.websocket_connect("/ws/events"):
        pass
