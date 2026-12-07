"""Live events over a WebSocket: ``/ws/events``.

Each message is one event envelope as JSON, exactly as it is on the bus
(``docs/events/`` has the payload schemas). Clients choose streams with
``?stream=exec.fills&stream=strat.decisions``; by default they get every stream
except the high-volume market data (``md.books``, ``md.trades``). Events of
other modes are dropped (``?mode=``, default ``MODE``).

Only new events are sent; load history from the REST endpoints first. The
connection needs a valid session (cookie or ``?token=``), and a browser
``Origin`` must be in ``API_ALLOWED_ORIGINS``; otherwise, or for an unknown
stream or mode, the handshake is refused.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from redis.asyncio import Redis

from api.deps import Resources, request_token
from common.bus import decode_entry
from common.enums import Mode, Stream
from common.events import encode
from common.logs import get_logger

router = APIRouter()
log = get_logger(__name__)

DEFAULT_STREAMS: tuple[Stream, ...] = tuple(
    s for s in Stream if s not in (Stream.MD_BOOKS, Stream.MD_TRADES)
)
BLOCK_MS = 5000
"""How long one XREAD waits for new entries before looping."""
BATCH = 100


async def forward_events(
    redis: Redis,
    streams: tuple[Stream, ...],
    mode: Mode,
    send: Any,
    on_sent: Any = None,
) -> None:
    """Read new entries from ``streams`` forever and ``await send(json)`` each one."""
    last: dict[str, str] = {}
    for stream in streams:
        # Start after the newest entry now, so only new events are sent.
        newest: Any = await redis.xrevrange(stream.value, count=1)
        last[stream.value] = newest[0][0].decode() if newest else "0-0"
    while True:
        result: Any = await redis.xread(last, count=BATCH, block=BLOCK_MS)  # type: ignore[arg-type]
        for stream_name, entries in result or []:
            name = stream_name.decode() if isinstance(stream_name, bytes) else stream_name
            for entry_id, fields in entries:
                last[name] = entry_id.decode() if isinstance(entry_id, bytes) else entry_id
                try:
                    envelope = decode_entry(fields)
                except ValueError:
                    log.warning("undecodable stream entry skipped", stream=name)
                    continue
                if envelope.mode is not mode:
                    continue
                await send(encode(envelope))
                if on_sent is not None:
                    on_sent()


def _parse(websocket: WebSocket, resources: Resources) -> tuple[tuple[Stream, ...], Mode]:
    params = websocket.query_params
    names = params.getlist("stream")
    streams = tuple(dict.fromkeys(Stream(n) for n in names)) if names else DEFAULT_STREAMS
    mode = Mode(params["mode"]) if "mode" in params else resources.settings.mode
    return streams, mode


@router.websocket("/ws/events")
async def events(websocket: WebSocket) -> None:
    resources: Resources = websocket.app.state.resources
    origin = websocket.headers.get("origin")
    if origin is not None and origin.rstrip("/") not in resources.api.allowed_origins:
        await websocket.close(code=4403, reason="origin not allowed")
        return
    token = request_token(websocket.headers, websocket.cookies) or websocket.query_params.get(
        "token"
    )
    if not resources.signer.verify(token, resources.clock()):
        await websocket.close(code=4401, reason="not logged in")
        return
    try:
        streams, mode = _parse(websocket, resources)
    except ValueError as exc:
        await websocket.close(code=4400, reason=str(exc)[:120])
        return

    await websocket.accept()
    resources.metrics.ws_clients.inc()
    log.info("event socket opened", streams=[s.value for s in streams], mode=mode.value)
    pump = asyncio.create_task(
        forward_events(
            resources.redis,
            streams,
            mode,
            websocket.send_text,
            resources.metrics.ws_events.inc,
        )
    )
    try:
        # Wait for the client to go away (we ignore anything it sends) or the pump to fail.
        receiver = asyncio.create_task(_drain(websocket))
        done, _ = await asyncio.wait({pump, receiver}, return_when=asyncio.FIRST_COMPLETED)
        receiver.cancel()
        if pump in done and pump.exception() is not None:
            log.error("event socket failed", error=repr(pump.exception()))
            with contextlib.suppress(Exception):
                await websocket.close(code=1011)
    finally:
        pump.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await pump
        resources.metrics.ws_clients.dec()
        log.info("event socket closed")


async def _drain(websocket: WebSocket) -> None:
    with contextlib.suppress(WebSocketDisconnect):
        while True:
            await websocket.receive_text()
