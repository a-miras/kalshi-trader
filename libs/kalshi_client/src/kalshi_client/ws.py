"""WebSocket manager: live order books with sequence checks and resubscribe.

How it works:

1. Connect with signed headers (``GET /trade-api/ws/v2``).
2. Subscribe to ``orderbook_delta`` for the configured markets, plus any extra
   per-market channels (such as ``trade``) and global channels that take no
   market filter (such as ``market_lifecycle_v2``). Kalshi sends an
   ``orderbook_snapshot`` per market, then ``orderbook_delta`` messages.
3. Every message on a subscription carries ``seq``, which must increase by
   exactly 1. A gap means messages were lost, so the affected books are marked
   unsynced and a fresh snapshot is requested (``update_subscription`` with
   ``get_snapshot``). Deltas for an unsynced book are buffered until its
   snapshot arrives; the ones newer than the snapshot (by Kalshi's exchange
   ``clock``) are then replayed, and deltas the snapshot already includes are
   ignored. If the snapshot doesn't come in time, reconnect.
4. On disconnect, every book is marked unsynced, and the manager reconnects
   with backoff, re-signs, and resubscribes (Kalshi forgets subscriptions).

Consumers iterate :meth:`KalshiWebSocket.events` and read
:attr:`KalshiWebSocket.books`. Never trade on a book whose ``synced`` is False.
Kalshi's ping/pong heartbeats are handled by the ``websockets`` library.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

from common.enums import Side
from common.logs import get_logger
from common.money import Price
from kalshi_client.errors import KalshiAuthError, KalshiError, OrderbookInconsistent
from kalshi_client.orderbook import LocalOrderbook
from kalshi_client.rate_limit import Backoff
from kalshi_client.signer import WS_SIGN_PATH, Signer

__all__ = [
    "BookChange",
    "BookUpdated",
    "ChannelMessage",
    "ConnectionChanged",
    "KalshiWebSocket",
    "Resyncing",
    "WsEvent",
]

log = get_logger(__name__)

ORDERBOOK_CHANNEL = "orderbook_delta"
TERMINAL_ERROR_CODES = {10, 25}  # channel error, subscription buffer overflow
AUTH_ERROR_CODE = 9


@dataclass(frozen=True, slots=True)
class BookChange:
    """The one level a delta changed."""

    side: Side
    price: Price
    delta: Decimal
    clock: int | None
    exchange_ts: datetime | None


@dataclass(frozen=True, slots=True)
class BookUpdated:
    market_ticker: str
    kind: str  # "snapshot" or "delta"
    seq: int
    change: BookChange | None = None
    """What changed, when ``kind`` is "delta"."""


@dataclass(frozen=True, slots=True)
class Resyncing:
    reason: str
    market_tickers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ConnectionChanged:
    connected: bool
    reason: str


@dataclass(frozen=True, slots=True)
class ChannelMessage:
    """A message from a non-orderbook channel (trade, lifecycle, fills...), unparsed."""

    type: str
    msg: dict[str, Any]
    seq: int | None


WsEvent = BookUpdated | Resyncing | ConnectionChanged | ChannelMessage


class _Reconnect(Exception):
    """Internal signal: drop this connection and reconnect."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class _SessionState:
    """Per-connection state: Kalshi forgets subscriptions on reconnect."""

    next_id: int = 1
    orderbook_sid: int | None = None
    expected_seq: dict[int, int] = field(default_factory=dict)
    resync_deadline: float | None = None


Connector = Callable[..., Any]


class KalshiWebSocket:
    """Maintains local order books for ``market_tickers`` over one WebSocket."""

    def __init__(
        self,
        url: str,
        signer: Signer,
        market_tickers: Sequence[str],
        *,
        extra_channels: Sequence[str] = (),
        global_channels: Sequence[str] = (),
        backoff: Backoff | None = None,
        resync_timeout: float = 5.0,
        max_reconnects: int | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
        connector: Connector = connect,
    ) -> None:
        if not market_tickers:
            raise ValueError("at least one market ticker is required")
        self.url = url
        self._signer = signer
        self.market_tickers = tuple(dict.fromkeys(market_tickers))
        self.extra_channels = tuple(extra_channels)
        """Channels subscribed for ``market_tickers`` only."""
        self.global_channels = tuple(global_channels)
        """Channels that don't accept a market filter; they cover every market."""
        self.books: dict[str, LocalOrderbook] = {t: LocalOrderbook(t) for t in self.market_tickers}
        self._backoff = backoff or Backoff()
        self._resync_timeout = resync_timeout
        self._max_reconnects = max_reconnects
        self._sleep = sleep
        self._rng = rng or random.Random()  # jitter only
        self._connector = connector
        self._closed = False
        self.connections = 0
        """Number of successful connections so far (for monitoring and tests)."""

    def is_synced(self, market_ticker: str) -> bool:
        return self.books[market_ticker].synced

    def close(self) -> None:
        """Stop after the current message; :meth:`events` then returns."""
        self._closed = True

    def _stopping(self) -> bool:
        # A method call, so type checkers don't assume the flag can't change mid-loop.
        return self._closed

    # ----------------------------------------------------------------- main loop

    async def events(self) -> AsyncIterator[WsEvent]:
        """Connect, keep the books current, and yield what happened. Reconnects forever
        (or up to ``max_reconnects``); raises :class:`KalshiAuthError` on auth failure."""
        failures = 0
        while not self._closed:
            reason = "connection closed"
            try:
                headers = self._signer.headers("GET", WS_SIGN_PATH)
                async with self._connector(
                    self.url, additional_headers=headers, open_timeout=10
                ) as ws:
                    self.connections += 1
                    yield ConnectionChanged(True, "connected")
                    async for event in self._session(ws):
                        if isinstance(event, BookUpdated) and event.kind == "snapshot":
                            failures = 0  # healthy again: reset the backoff
                        yield event
                        if self._stopping():
                            break
            except InvalidStatus as exc:
                status = exc.response.status_code
                if status in (401, 403):
                    raise KalshiAuthError(
                        status, "websocket_handshake", "handshake rejected", path=WS_SIGN_PATH
                    ) from exc
                reason = f"handshake rejected with HTTP {status}"
            except _Reconnect as exc:
                reason = exc.reason
            except (ConnectionClosed, WebSocketException, OSError, TimeoutError) as exc:
                reason = f"{type(exc).__name__}: {exc}"
            if self._stopping():
                return
            for book in self.books.values():
                book.mark_unsynced()
            yield ConnectionChanged(False, reason)
            if self._max_reconnects is not None and failures >= self._max_reconnects:
                raise KalshiError(f"gave up after {failures} reconnect attempts: {reason}")
            delay = self._backoff.delay(failures, self._rng)
            log.warning("kalshi ws reconnecting", reason=reason, delay_s=round(delay, 2))
            failures += 1
            await self._sleep(delay)

    async def _session(self, ws: ClientConnection) -> AsyncIterator[WsEvent]:
        state = _SessionState()
        for book in self.books.values():
            book.mark_unsynced()
        await self._send(
            ws,
            state,
            "subscribe",
            {
                "channels": [ORDERBOOK_CHANNEL],
                "market_tickers": list(self.market_tickers),
                # Pin NO prices to NO-leg pricing so a future default change can't flip them.
                "use_yes_price": False,
            },
        )
        if self.extra_channels:
            await self._send(
                ws,
                state,
                "subscribe",
                {
                    "channels": list(self.extra_channels),
                    "market_tickers": list(self.market_tickers),
                },
            )
        if self.global_channels:
            await self._send(ws, state, "subscribe", {"channels": list(self.global_channels)})
        while True:
            raw = await self._recv(ws, state)
            try:
                message = json.loads(raw)
            except ValueError:
                log.warning("kalshi ws non-json message ignored")
                continue
            async for event in self._handle(ws, state, message):
                yield event

    async def _recv(self, ws: ClientConnection, state: _SessionState) -> str | bytes:
        if state.resync_deadline is None:
            return await ws.recv()
        remaining = state.resync_deadline - time.monotonic()
        if remaining <= 0:
            raise _Reconnect("snapshot after resync request did not arrive in time")
        try:
            return await asyncio.wait_for(ws.recv(), timeout=remaining)
        except TimeoutError:
            raise _Reconnect("snapshot after resync request did not arrive in time") from None

    async def _send(
        self, ws: ClientConnection, state: _SessionState, cmd: str, params: dict[str, Any]
    ) -> None:
        command = {"id": state.next_id, "cmd": cmd, "params": params}
        state.next_id += 1
        await ws.send(json.dumps(command))

    # ----------------------------------------------------------------- message handling

    async def _handle(
        self, ws: ClientConnection, state: _SessionState, message: dict[str, Any]
    ) -> AsyncIterator[WsEvent]:
        kind = message.get("type")
        msg = message.get("msg") or {}
        sid = message.get("sid")
        seq = message.get("seq")

        if kind == "subscribed":
            if msg.get("channel") == ORDERBOOK_CHANNEL:
                state.orderbook_sid = msg.get("sid")
            return
        if kind == "error":
            code = msg.get("code")
            text = msg.get("msg", "")
            if code == AUTH_ERROR_CODE:
                raise KalshiAuthError(403, "ws_error_9", str(text), path=WS_SIGN_PATH)
            if code in TERMINAL_ERROR_CODES:
                raise _Reconnect(f"terminal subscription error {code}: {text}")
            log.warning("kalshi ws error", code=code, error=text)
            return

        # Sequence check, per subscription.
        if isinstance(sid, int) and isinstance(seq, int):
            expected = state.expected_seq.get(sid)
            state.expected_seq[sid] = seq + 1
            if expected is not None and seq != expected:
                if sid == state.orderbook_sid:
                    yield await self._request_resync(
                        ws, state, f"seq gap: expected {expected}, got {seq}"
                    )
                    if kind != "orderbook_snapshot":
                        return
                else:
                    log.warning("kalshi ws seq gap", sid=sid, expected=expected, got=seq)

        if kind == "orderbook_snapshot":
            event = self._apply_snapshot(msg, seq)
            if event is not None:
                if all(book.synced for book in self.books.values()):
                    state.resync_deadline = None
                yield event
        elif kind == "orderbook_delta":
            event = self._apply_delta(msg, seq)
            if event is not None:
                yield event
        elif kind in ("ok", "unsubscribed"):
            return
        elif isinstance(kind, str):
            yield ChannelMessage(kind, msg, seq if isinstance(seq, int) else None)

    async def _request_resync(
        self, ws: ClientConnection, state: _SessionState, reason: str
    ) -> Resyncing:
        for book in self.books.values():
            book.mark_unsynced()
        state.resync_deadline = time.monotonic() + self._resync_timeout
        log.warning("kalshi ws resync", reason=reason)
        await self._send(
            ws,
            state,
            "update_subscription",
            {
                "sid": state.orderbook_sid,
                "action": "get_snapshot",
                "market_tickers": list(self.market_tickers),
            },
        )
        return Resyncing(reason, self.market_tickers)

    def _apply_snapshot(self, msg: dict[str, Any], seq: Any) -> BookUpdated | None:
        ticker = msg.get("market_ticker")
        book = self.books.get(ticker) if isinstance(ticker, str) else None
        if book is None:
            return None
        try:
            replayed = book.apply_snapshot(
                _levels(msg.get("yes_dollars_fp")),
                _levels(msg.get("no_dollars_fp")),
                _clock(msg),
            )
        except OrderbookInconsistent as exc:
            raise _Reconnect(f"book out of sync: {exc}") from exc
        if replayed:
            log.info("replayed deltas newer than snapshot", market=ticker, deltas=replayed)
        return BookUpdated(book.market_ticker, "snapshot", seq if isinstance(seq, int) else -1)

    def _apply_delta(self, msg: dict[str, Any], seq: Any) -> BookUpdated | None:
        ticker = msg.get("market_ticker")
        book = self.books.get(ticker) if isinstance(ticker, str) else None
        if book is None:
            return None  # not one of our markets
        try:
            side = Side(msg["side"])
            price = Price(msg["price_dollars"])
            delta = Decimal(msg["delta_fp"])
        except (KeyError, ValueError, TypeError) as exc:
            raise _Reconnect(f"malformed orderbook_delta: {exc}") from exc
        try:
            if not book.synced:
                # Waiting for a snapshot: keep the delta, it may be newer than the snapshot.
                book.buffer_delta(side, price, delta, _clock(msg))
                return None
            if not book.apply_delta(side, price, delta, _clock(msg)):
                return None  # already included in the snapshot
        except OrderbookInconsistent as exc:
            raise _Reconnect(f"book out of sync: {exc}") from exc
        change = BookChange(side, price, delta, _clock(msg), _exchange_ts(msg))
        return BookUpdated(book.market_ticker, "delta", seq if isinstance(seq, int) else -1, change)


def _clock(msg: dict[str, Any]) -> int | None:
    """Kalshi's exchange clock on a book message (None if absent)."""
    clock = msg.get("clock")
    return clock if isinstance(clock, int) and not isinstance(clock, bool) else None


def _exchange_ts(msg: dict[str, Any]) -> datetime | None:
    """When Kalshi recorded a change (None if absent or unusable)."""
    ts_ms = msg.get("ts_ms")
    if not isinstance(ts_ms, int) or isinstance(ts_ms, bool):
        return None
    try:
        return datetime.fromtimestamp(ts_ms / 1000, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _levels(raw: Any) -> list[tuple[Price, Decimal]]:
    if not raw:
        return []
    return [(Price(price), Decimal(count)) for price, count in raw]
