"""A fake Kalshi WebSocket server for tests.

It behaves like Kalshi's ``/trade-api/ws/v2`` endpoint closely enough to test
the client end to end:

* the handshake is rejected (401) unless the ``KALSHI-ACCESS-*`` headers carry
  a valid signature of ``timestamp + "GET" + "/trade-api/ws/v2"``;
* ``subscribe`` to ``orderbook_delta`` answers ``subscribed``, then one
  ``orderbook_snapshot`` per market; every message on the subscription has a
  contiguous ``seq``;
* ``update_subscription`` with ``get_snapshot`` re-sends snapshots;
* ``subscribe`` to ``trade`` (per market) and ``market_lifecycle_v2`` (global)
  answers ``subscribed`` with its own ``sid`` and ``seq`` counter.

Like Kalshi, every book change carries the exchange ``clock`` (one counter for
the whole exchange), and a snapshot includes every change with a clock at or
below its own. Real Kalshi can deliver a market's snapshot slightly out of
order with its deltas; :meth:`race_next_snapshot` reproduces that.

Test controls: :meth:`push_delta` (optionally skipping a ``seq`` to simulate
lost messages), :meth:`push_event` (several deltas sharing one clock),
:meth:`push_trade`, :meth:`push_lifecycle`, :meth:`drop_all`
(kill every connection), and ``ignore_snapshot_requests``. Every trade is also
kept in :attr:`FakeKalshiServer.trades` so a fake REST API can serve backfills.
The server keeps the true book, so tests can compare the client's copy with it.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from dataclasses import dataclass, field
from decimal import Decimal
from http import HTTPStatus
from types import TracebackType
from typing import Any, Self
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.datastructures import Headers
from websockets.http11 import Request, Response

WS_PATH = "/trade-api/ws/v2"
GLOBAL_CHANNELS = {"market_lifecycle_v2"}  # Kalshi doesn't filter these by market
OTHER_CHANNELS = {"trade"} | GLOBAL_CHANNELS
Book = dict[str, dict[str, Decimal]]  # side -> price string -> count


@dataclass
class _Client:
    connection: ServerConnection
    sid: int | None = None
    seq: int = 0
    tickers: list[str] = field(default_factory=list)
    # Other channels: channel -> sid, sid -> last seq, channel -> tickers (None = all).
    channel_sids: dict[str, int] = field(default_factory=dict)
    channel_seq: dict[int, int] = field(default_factory=dict)
    channel_tickers: dict[str, list[str] | None] = field(default_factory=dict)


@dataclass(frozen=True)
class FakeTrade:
    trade_id: str
    ticker: str
    yes_price: str
    count: str
    taker_side: str
    ts_ms: int


class FakeKalshiServer:
    def __init__(self, public_key: Ed25519PublicKey, books: dict[str, Book]) -> None:
        self._public_key = public_key
        self.books: dict[str, Book] = {
            ticker: {side: dict(levels) for side, levels in book.items()}
            for ticker, book in books.items()
        }
        self.clients: list[_Client] = []
        self.commands: list[dict[str, Any]] = []
        self.accepted_handshakes = 0
        self.rejected_handshakes = 0
        self.ignore_snapshot_requests = False
        self.trades: list[FakeTrade] = []
        self.clock = 0
        """Exchange clock: increases by 1 on every book change."""
        self._races: dict[str, tuple[str, list[tuple[str, str, str]]]] = {}
        self._server: Server | None = None
        self._next_sid = 1

    # ----------------------------------------------------------------- lifecycle

    async def __aenter__(self) -> Self:
        self._server = await serve(
            self._handler, "127.0.0.1", 0, process_request=self._check_auth, compression=None
        )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    @property
    def url(self) -> str:
        assert self._server is not None
        port = next(iter(self._server.sockets)).getsockname()[1]
        return f"ws://127.0.0.1:{port}{WS_PATH}"

    # ----------------------------------------------------------------- auth

    def _check_auth(self, connection: ServerConnection, request: Request) -> Response | None:
        path = urlsplit(request.path).path
        if path != WS_PATH:
            self.rejected_handshakes += 1
            return connection.respond(HTTPStatus.NOT_FOUND, "not found\n")
        headers: Headers = request.headers
        key = headers.get("KALSHI-ACCESS-KEY")
        ts = headers.get("KALSHI-ACCESS-TIMESTAMP", "")
        signature = headers.get("KALSHI-ACCESS-SIGNATURE", "")
        try:
            fresh = abs(int(ts) - time.time_ns() // 1_000_000) <= 30_000
            self._public_key.verify(base64.b64decode(signature), f"{ts}GET{path}".encode())
        except (ValueError, InvalidSignature):
            fresh = False
        if not key or not fresh:
            self.rejected_handshakes += 1
            return connection.respond(HTTPStatus.UNAUTHORIZED, "authentication failed\n")
        self.accepted_handshakes += 1
        return None

    # ----------------------------------------------------------------- protocol

    async def _handler(self, connection: ServerConnection) -> None:
        client = _Client(connection)
        self.clients.append(client)
        try:
            async for raw in connection:
                command = json.loads(raw)
                self.commands.append(command)
                await self._command(client, command)
        except Exception:  # connection dropped mid-send; the client will reconnect
            return
        finally:
            self.clients.remove(client)

    async def _command(self, client: _Client, command: dict[str, Any]) -> None:
        cmd, params, cid = command.get("cmd"), command.get("params", {}), command.get("id")
        if cmd == "subscribe" and "orderbook_delta" in params.get("channels", []):
            client.sid = self._next_sid
            self._next_sid += 1
            client.tickers = list(params.get("market_tickers") or [params.get("market_ticker")])
            await self._send(
                client,
                {
                    "id": cid,
                    "type": "subscribed",
                    "msg": {"channel": "orderbook_delta", "sid": client.sid},
                },
                with_seq=False,
            )
            for ticker in client.tickers:
                await self._send_snapshot(client, ticker)
        elif cmd == "subscribe" and set(params.get("channels", [])) <= OTHER_CHANNELS:
            for channel in params["channels"]:
                sid = self._next_sid
                self._next_sid += 1
                client.channel_sids[channel] = sid
                client.channel_seq[sid] = 0
                client.channel_tickers[channel] = (
                    None if channel in GLOBAL_CHANNELS else list(params.get("market_tickers", []))
                )
                await self._send(
                    client,
                    {"id": cid, "type": "subscribed", "msg": {"channel": channel, "sid": sid}},
                    with_seq=False,
                )
        elif cmd == "update_subscription" and params.get("action") == "get_snapshot":
            if self.ignore_snapshot_requests:
                return
            for ticker in params.get("market_tickers", client.tickers):
                await self._send_snapshot(client, ticker)
        else:
            await self._send(
                client,
                {"id": cid, "type": "error", "msg": {"code": 5, "msg": "Unknown command"}},
                with_seq=False,
            )

    async def _send_snapshot(self, client: _Client, ticker: str) -> None:
        race = self._races.pop(ticker, None)
        if race is None:
            await self._snapshot(client, ticker, self.books.get(ticker), self.clock)
            return
        kind, changes = race
        if kind == "deltas_first":
            # Kalshi builds the snapshot, then newer changes overtake it on the wire:
            # their deltas arrive first, then the (older) snapshot.
            stale = {side: dict(levels) for side, levels in self.books[ticker].items()}
            stale_clock = self.clock
            for side, price, delta in changes:
                await self._send(client, self._apply_change(ticker, side, price, delta))
            await self._snapshot(client, ticker, stale, stale_clock)
        else:  # "deltas_after": the snapshot already includes deltas that arrive after it
            messages = [
                self._apply_change(ticker, side, price, delta) for side, price, delta in changes
            ]
            await self._snapshot(client, ticker, self.books[ticker], self.clock)
            for message in messages:
                await self._send(client, message)

    async def _snapshot(self, client: _Client, ticker: str, book: Book | None, clock: int) -> None:
        book = book or {"yes": {}, "no": {}}

        def levels(side: str) -> list[list[str]]:
            ordered = sorted(book.get(side, {}).items(), key=lambda kv: Decimal(kv[0]))
            return [[price, format(count, ".2f")] for price, count in ordered]

        msg: dict[str, Any] = {"market_ticker": ticker, "market_id": "", "clock": clock}
        if levels("yes"):
            msg["yes_dollars_fp"] = levels("yes")
        if levels("no"):
            msg["no_dollars_fp"] = levels("no")
        await self._send(client, {"type": "orderbook_snapshot", "msg": msg})

    def _apply_change(
        self, ticker: str, side: str, price: str, delta: str, *, tick: bool = True
    ) -> dict[str, Any]:
        """Change the true book, advance the clock, and return the delta message.

        ``tick=False`` keeps the current clock: another change from the same event.
        """
        levels = self.books.setdefault(ticker, {"yes": {}, "no": {}}).setdefault(side, {})
        new = levels.get(price, Decimal(0)) + Decimal(delta)
        if new < 0:
            raise ValueError("fake server: delta would make the level negative")
        if new == 0:
            levels.pop(price, None)
        else:
            levels[price] = new
        if tick:
            self.clock += 1
        return {
            "type": "orderbook_delta",
            "msg": {
                "market_ticker": ticker,
                "market_id": "",
                "clock": self.clock,
                "price_dollars": price,
                "delta_fp": delta,
                "side": side,
                "ts_ms": time.time_ns() // 1_000_000,
            },
        }

    async def _send(
        self, client: _Client, message: dict[str, Any], *, with_seq: bool = True, skip: int = 0
    ) -> None:
        if with_seq and client.sid is not None:
            client.seq += 1 + skip
            message = {**message, "sid": client.sid, "seq": client.seq}
        message["sending_ts_ms"] = time.time_ns() // 1_000_000
        await client.connection.send(json.dumps(message))

    # ----------------------------------------------------------------- test controls

    async def push_delta(
        self, ticker: str, side: str, price: str, delta: str, *, skip_seq: bool = False
    ) -> None:
        """Change the true book and tell every subscribed client.

        ``skip_seq`` jumps the sequence number, as if a message had been lost.
        """
        message = self._apply_change(ticker, side, price, delta)
        for client in list(self.clients):
            if client.sid is not None and ticker in client.tickers:
                await self._send(client, dict(message), skip=1 if skip_seq else 0)

    async def push_event(self, ticker: str, changes: list[tuple[str, str, str]]) -> None:
        """One exchange event that changes several levels (side, price, delta).

        Like Kalshi, every delta from the event carries the same ``clock``: for
        example an amended quote (one level down, another up) or a trade that
        takes liquidity on both sides.
        """
        messages = [
            self._apply_change(ticker, side, price, delta, tick=i == 0)
            for i, (side, price, delta) in enumerate(changes)
        ]
        for message in messages:
            for client in list(self.clients):
                if client.sid is not None and ticker in client.tickers:
                    await self._send(client, dict(message))

    async def _broadcast(
        self, channel: str, ticker: str, message: dict[str, Any], *, skip_seq: bool
    ) -> None:
        for client in list(self.clients):
            sid = client.channel_sids.get(channel)
            tickers = client.channel_tickers.get(channel)
            if sid is None or (tickers is not None and ticker not in tickers):
                continue
            client.channel_seq[sid] += 2 if skip_seq else 1
            out = {**message, "sid": sid, "seq": client.channel_seq[sid]}
            out["sending_ts_ms"] = time.time_ns() // 1_000_000
            await client.connection.send(json.dumps(out))

    async def push_trade(
        self,
        ticker: str,
        yes_price: str,
        count: str,
        taker_side: str = "yes",
        *,
        broadcast: bool = True,
        skip_seq: bool = False,
    ) -> FakeTrade:
        """Record a public trade and (unless ``broadcast`` is False) send it on ``trade``.

        ``broadcast=False`` simulates a trade the client missed, for example while
        disconnected; it is still served by the REST trade history.
        """
        trade = FakeTrade(
            trade_id=f"trade-{len(self.trades) + 1}",
            ticker=ticker,
            yes_price=yes_price,
            count=count,
            taker_side=taker_side,
            ts_ms=time.time_ns() // 1_000_000,
        )
        self.trades.append(trade)
        if broadcast:
            no_price = format(Decimal(1) - Decimal(yes_price), ".4f")
            message = {
                "type": "trade",
                "msg": {
                    "trade_id": trade.trade_id,
                    "market_ticker": ticker,
                    "yes_price_dollars": yes_price,
                    "no_price_dollars": no_price,
                    "count_fp": count,
                    "taker_side": taker_side,
                    "taker_outcome_side": taker_side,
                    "taker_book_side": "bid" if taker_side == "yes" else "ask",
                    "is_block_trade": False,
                    "ts": trade.ts_ms // 1000,
                    "ts_ms": trade.ts_ms,
                },
            }
            await self._broadcast("trade", ticker, message, skip_seq=skip_seq)
        return trade

    async def push_lifecycle(self, ticker: str, event_type: str, **fields: Any) -> None:
        """Send a ``market_lifecycle_v2`` message, e.g. ``event_type="determined"``."""
        message = {
            "type": "market_lifecycle_v2",
            "msg": {"market_ticker": ticker, "event_type": event_type, **fields},
        }
        await self._broadcast("market_lifecycle_v2", ticker, message, skip_seq=False)

    def race_next_snapshot(
        self, ticker: str, changes: list[tuple[str, str, str]], *, deltas_first: bool = True
    ) -> None:
        """Make the next snapshot of ``ticker`` race with ``changes`` (side, price, delta).

        ``deltas_first``: the changes happen just after the snapshot is taken, and
        their deltas reach the client before the snapshot does. Otherwise the
        changes are already in the snapshot, and their deltas arrive after it.
        """
        self._races[ticker] = ("deltas_first" if deltas_first else "deltas_after", changes)

    async def drop_all(self) -> None:
        """Close every connection, as if Kalshi restarted or the network blipped."""
        for client in list(self.clients):
            await client.connection.close(code=1012, reason="service restart")

    def truth(self, ticker: str) -> dict[str, dict[str, Decimal]]:
        """The true book as ``{side: {price: count}}``."""
        book = self.books.get(ticker, {})
        return {side: dict(book.get(side, {})) for side in ("yes", "no")}

    def snapshot_requests(self) -> int:
        return sum(
            1
            for c in self.commands
            if c.get("cmd") == "update_subscription"
            and c.get("params", {}).get("action") == "get_snapshot"
        )

    def subscribe_count(self) -> int:
        return sum(1 for c in self.commands if c.get("cmd") == "subscribe")


async def wait_until(predicate: Any, timeout: float = 5.0) -> None:
    """Poll ``predicate()`` until true, or fail the test after ``timeout`` seconds."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.01)
