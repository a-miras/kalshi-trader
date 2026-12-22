"""The ingester service: one WebSocket for every live market of the followed series.

Event flow:

* ``orderbook_snapshot``/``orderbook_delta`` → local book → ``book.updated`` on
  ``md.books``. Every change is also recorded, along with each fresh exchange
  snapshot and a copy of every synced book each ``snapshot_interval`` (ADR 0009).
* ``trade`` → ``trade.public`` on ``md.trades`` and in ``trades_public``.
* ``market_lifecycle_v2`` → ``market.status`` on ``md.status`` and in ``markets``.

Recovery:

* Book sequence gaps and disconnects are handled by
  :class:`~kalshi_client.ws.KalshiWebSocket` (resync or reconnect). A book is
  never published while it is out of sync.
* Trades can't be replayed over the WebSocket, so after a disconnect or a gap
  in the trade channel's ``seq`` the missed window is backfilled from
  ``GET /markets/trades``. Storage deduplicates by trade id, so only trades not
  seen before are published.
* The catalog is re-synced every ``catalog_refresh_interval`` (and soon after
  Kalshi announces a new market in a followed series). If the set of live
  markets changed, the WebSocket is reopened with the new list.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from common.book_history import BookDelta, BookSnapshot
from common.bus import Publisher
from common.config import Settings
from common.enums import Mode, SnapshotOrigin, Source, Stream
from common.events import Heartbeat, Payload, PublicTrade, new_envelope
from common.logs import get_logger
from ingester.catalog import CatalogSnapshot, sync_catalog
from ingester.config import IngesterSettings
from ingester.metrics import Metrics
from ingester.recorder import BookRecorder
from ingester.store import MarketDataStore
from ingester.translate import book_event, status_from_lifecycle, trade_from_rest, trade_from_ws
from ingester.verify import BookCheck, CheckResult, CheckStats
from kalshi_client.rest import KalshiRestClient
from kalshi_client.signer import Signer
from kalshi_client.ws import (
    BookUpdated,
    ChannelMessage,
    ConnectionChanged,
    KalshiWebSocket,
    Resyncing,
    WsEvent,
)

__all__ = ["LIFECYCLE_CHANNEL", "TRADE_CHANNEL", "Ingester", "WsFactory"]

log = get_logger(__name__)

TRADE_CHANNEL = "trade"
LIFECYCLE_CHANNEL = "market_lifecycle_v2"
BACKFILL_OVERLAP = timedelta(seconds=2)
"""Backfills start a little before the gap: Kalshi filters on whole seconds, and
duplicates are dropped anyway."""

WsFactory = Callable[[Sequence[str]], KalshiWebSocket]
"""Builds a WebSocket manager for a list of market tickers."""
Clock = Callable[[], datetime]
Sleep = Callable[[float], Awaitable[None]]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Ingester:
    """Runs until :meth:`stop` is called (or a store/bus error escapes)."""

    def __init__(
        self,
        *,
        config: IngesterSettings,
        mode: Mode,
        rest: KalshiRestClient,
        ws_factory: WsFactory,
        store: MarketDataStore,
        publisher: Publisher,
        metrics: Metrics | None = None,
        clock: Clock = _utc_now,
        sleep: Sleep = asyncio.sleep,
        backfill_delay: float = 1.0,
    ) -> None:
        self.config = config
        self.mode = mode
        self._rest = rest
        self._ws_factory = ws_factory
        self._store = store
        self._publisher = publisher
        self.metrics = metrics or Metrics()
        self._recorder = BookRecorder(store, self.metrics)
        self._clock = clock
        self._sleep = sleep
        self._backfill_delay = backfill_delay
        self._instance = socket.gethostname()

        self.catalog: CatalogSnapshot | None = None
        self.ws: KalshiWebSocket | None = None
        self.check_stats = CheckStats()
        self._started_at = clock()
        self._stop = asyncio.Event()
        self._restart = asyncio.Event()
        self._refresh_now = asyncio.Event()
        self._last_seq: dict[str, int] = {}
        self._last_received: datetime | None = None
        self._trade_seq: int | None = None
        self._last_trade_ts: datetime | None = None
        self._gap_since: datetime | None = None
        self._backfills: set[asyncio.Task[None]] = set()
        self._verify_cursor = 0

    # ----------------------------------------------------------------- lifecycle

    @classmethod
    def ws_factory_for(cls, settings: Settings, **kwargs: Any) -> WsFactory:
        """The production factory: a signed WebSocket to ``settings.kalshi_ws_url``."""
        if not settings.kalshi_key_id or not settings.kalshi_private_key_path:
            raise ValueError(
                "the Kalshi WebSocket needs KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PATH "
                "(a demo key is enough; see docs/runbooks/kalshi-demo-key.md)"
            )
        signer = Signer.from_file(settings.kalshi_key_id, settings.kalshi_private_key_path)

        def factory(tickers: Sequence[str]) -> KalshiWebSocket:
            return KalshiWebSocket(
                settings.kalshi_ws_url,
                signer,
                tickers,
                extra_channels=(TRADE_CHANNEL,),
                global_channels=(LIFECYCLE_CHANNEL,),
                **kwargs,
            )

        return factory

    def stop(self) -> None:
        self._stop.set()

    @property
    def tickers(self) -> tuple[str, ...]:
        return self.ws.market_tickers if self.ws is not None else ()

    async def refresh_catalog(self) -> CatalogSnapshot:
        """Sync series, events and markets now."""
        self.catalog = await sync_catalog(
            self._rest, self._store, self.config.series, self._clock()
        )
        return self.catalog

    async def run(self) -> None:
        """Sync the catalog, then stream until stopped. Reopens the WebSocket whenever
        the set of live markets changes."""
        catalog = await self.refresh_catalog()
        while not self._stop.is_set():
            tickers = self._limit(catalog.live_tickers())
            if not tickers:
                log.warning("no live markets in the followed series; waiting for the catalog")
                await self._wait_for_markets()
                catalog = self.catalog or catalog
                continue
            await self._stream(tickers)
            catalog = self.catalog or catalog

    def _limit(self, tickers: tuple[str, ...]) -> tuple[str, ...]:
        if len(tickers) > self.config.max_markets:
            log.warning(
                "too many markets; subscribing to the first ones",
                found=len(tickers),
                limit=self.config.max_markets,
            )
        return tickers[: self.config.max_markets]

    async def _wait_for_markets(self) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stop.wait(), self.config.catalog_refresh_interval)
        if not self._stop.is_set():
            await self.refresh_catalog()

    async def _stream(self, tickers: tuple[str, ...]) -> None:
        self._restart.clear()
        self.ws = ws = self._ws_factory(tickers)
        self._last_seq = {}
        self.metrics.markets.set(len(tickers))
        log.info("streaming markets", markets=len(tickers))
        tasks = [
            asyncio.create_task(self._consume(ws), name="consume"),
            asyncio.create_task(self._recorder.run(self.config.flush_interval), name="recorder"),
            asyncio.create_task(self._every(self.config.snapshot_interval, self.snapshot_all)),
            asyncio.create_task(self._every(self.config.heartbeat_interval, self.heartbeat)),
            asyncio.create_task(self._every(self.config.verify_interval, self.verify_next)),
            asyncio.create_task(self._catalog_loop(), name="catalog"),
        ]
        stop = asyncio.create_task(self._stop.wait())
        restart = asyncio.create_task(self._restart.wait())
        try:
            done, _ = await asyncio.wait(
                [*tasks, stop, restart], return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                if task in tasks and not task.cancelled() and task.exception() is not None:
                    raise task.exception()  # type: ignore[misc]
        finally:
            ws.close()
            for task in [*tasks, stop, restart, *self._backfills]:
                task.cancel()
            await asyncio.gather(*tasks, stop, restart, *self._backfills, return_exceptions=True)
            self._backfills.clear()
            self.metrics.connected.set(0)
            await self._recorder.flush()

    async def _every(self, interval: float, action: Callable[[], Awaitable[Any]]) -> None:
        while True:
            await self._sleep(interval)
            await action()

    async def _catalog_loop(self) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    self._refresh_now.wait(), self.config.catalog_refresh_interval
                )
            self._refresh_now.clear()
            catalog = await self.refresh_catalog()
            if self._limit(catalog.live_tickers()) != self.tickers:
                log.info("live markets changed; reopening the websocket")
                self._restart.set()
                return

    # ----------------------------------------------------------------- websocket events

    async def _consume(self, ws: KalshiWebSocket) -> None:
        async for event in ws.events():
            await self.handle(ws, event)

    async def handle(self, ws: KalshiWebSocket, event: WsEvent) -> None:
        """Process one WebSocket event (public for tests)."""
        if isinstance(event, BookUpdated):
            await self._on_book(ws, event)
        elif isinstance(event, ChannelMessage):
            if event.type == TRADE_CHANNEL:
                await self._on_trade(event)
            elif event.type == LIFECYCLE_CHANNEL:
                await self._on_lifecycle(event.msg)
            elif (
                event.type == "event_lifecycle"
                and event.msg.get("series_ticker") in self.config.series
            ):
                # A new event in a followed series (sent on the lifecycle channel).
                self._refresh_now.set()
        elif isinstance(event, ConnectionChanged):
            self._on_connection(event)
        elif isinstance(event, Resyncing):
            self.metrics.resyncs.inc()
            log.warning("books resyncing", reason=event.reason)
        self.metrics.synced_books.set(sum(book.synced for book in ws.books.values()))

    async def _on_book(self, ws: KalshiWebSocket, event: BookUpdated) -> None:
        book = ws.books[event.market_ticker]
        if not book.synced:
            return
        self.metrics.book_updates.labels(event.kind).inc()
        self._last_seq[event.market_ticker] = event.seq
        payload = book_event(book, event.seq, self._received_now())
        # Record before the first await: nothing can change the book in between.
        if event.kind == "snapshot":
            self._recorder.add(BookSnapshot(payload, SnapshotOrigin.EXCHANGE))
        elif event.change is not None and event.change.delta != 0:
            change = event.change
            self._recorder.add(
                BookDelta(
                    market_ticker=payload.market_ticker,
                    received_ts=payload.received_ts,
                    seq=payload.seq,
                    side=change.side,
                    price=change.price,
                    delta=change.delta,
                    clock=change.clock,
                    exchange_ts=change.exchange_ts,
                )
            )
        await self._publish(payload)
        if event.kind == "snapshot" and self._gap_since is not None:
            # First snapshot after a reconnect: subscriptions are live again.
            self._schedule_backfill(self._gap_since)
            self._gap_since = None

    def _received_now(self) -> datetime:
        """Now, but always later than the last time returned.

        Stored book rows are replayed in this order, so two rows must never tie or
        go backwards, even if the computer's clock does.
        """
        now = self._clock()
        if self._last_received is not None and now <= self._last_received:
            now = self._last_received + timedelta(microseconds=1)
        self._last_received = now
        return now

    def _on_connection(self, event: ConnectionChanged) -> None:
        self.metrics.connected.set(1 if event.connected else 0)
        if event.connected:
            log.info("websocket connected")
            return
        self.metrics.disconnects.inc()
        log.warning("websocket disconnected", reason=event.reason)
        self._trade_seq = None  # seq restarts on the new connection
        if self._gap_since is None:
            self._gap_since = self._last_trade_ts or self._clock()

    async def _on_trade(self, event: ChannelMessage) -> None:
        if event.seq is not None:
            expected = None if self._trade_seq is None else self._trade_seq + 1
            self._trade_seq = event.seq
            if expected is not None and event.seq != expected:
                log.warning("trade channel gap", expected=expected, got=event.seq)
                self._schedule_backfill(self._last_trade_ts or self._clock())
        try:
            trade = trade_from_ws(event.msg)
        except ValueError as exc:
            log.warning("bad trade message ignored", error=str(exc))
            return
        if trade.market_ticker not in self.tickers:
            return
        await self._save_trades([trade], source="ws")

    async def _save_trades(self, trades: Sequence[PublicTrade], *, source: str) -> None:
        new = await self._store.save_trades(trades)
        for trade in sorted(new, key=lambda t: t.exchange_ts):
            await self._publish(trade)
        if new:
            self.metrics.trades.labels(source).inc(len(new))
            latest = max(t.exchange_ts for t in new)
            if self._last_trade_ts is None or latest > self._last_trade_ts:
                self._last_trade_ts = latest

    async def _on_lifecycle(self, msg: dict[str, Any]) -> None:
        ticker = msg.get("market_ticker")
        if not isinstance(ticker, str):
            return
        if msg.get("event_type") == "created" and any(
            ticker.startswith(f"{series}-") for series in self.config.series
        ):
            self._refresh_now.set()
            return
        known = self.catalog is not None and ticker in self.catalog.markets
        if not known:
            return
        try:
            change = status_from_lifecycle(msg)
        except ValueError as exc:
            log.warning("bad lifecycle message ignored", error=str(exc))
            return
        if change is None:
            return
        if await self._store.save_status(change):
            self.metrics.status_changes.inc()
            await self._publish(change)
            log.info("market status", market=ticker, status=change.status.value)

    # ----------------------------------------------------------------- trade backfill

    def _schedule_backfill(self, since: datetime) -> None:
        self.metrics.trade_gaps.inc()
        task = asyncio.create_task(self._backfill(since - BACKFILL_OVERLAP))
        self._backfills.add(task)
        task.add_done_callback(self._backfills.discard)

    async def _backfill(self, since: datetime) -> None:
        # Give the trade subscription a moment to go live, so nothing falls between.
        await self._sleep(self._backfill_delay)
        trades: list[PublicTrade] = []
        for ticker in self.tickers:
            async for trade in self._rest.iter_trades(ticker=ticker, min_ts=since):
                trades.append(trade_from_rest(trade))
        await self._save_trades(trades, source="backfill")
        log.info("trades backfilled", since=since.isoformat(), fetched=len(trades))

    # ----------------------------------------------------------------- timers

    async def snapshot_all(self) -> int:
        """Record a copy of every synced book now. Returns how many."""
        if self.ws is None:
            return 0
        stored = 0
        for ticker, book in self.ws.books.items():
            if book.synced:
                copy = book_event(book, self._last_seq.get(ticker, 0), self._received_now())
                self._recorder.add(BookSnapshot(copy, SnapshotOrigin.TIMER))
                stored += 1
        return stored

    async def heartbeat(self) -> None:
        books = self.ws.books.values() if self.ws is not None else ()
        synced = sum(book.synced for book in books)
        total = len(self.tickers)
        healthy = total > 0 and synced == total
        await self._publish(
            Heartbeat(
                service=Source.INGESTER,
                instance=self._instance,
                started_at=self._started_at,
                status="ok" if healthy else "degraded",
                detail=f"{synced}/{total} books synced; book checks: {self.check_stats.summary()}",
            )
        )

    async def verify_next(self) -> CheckResult | None:
        """Compare the next market's local book with a REST snapshot (round robin)."""
        if self.ws is None or not self.tickers:
            return None
        ticker = self.tickers[self._verify_cursor % len(self.tickers)]
        self._verify_cursor += 1
        check = BookCheck(self._rest.get_orderbook, self._sleep, self.config.verify_retry_delay)
        result, detail = await check.run(self.ws.books[ticker])
        self.check_stats.add(result, detail)
        self.metrics.book_checks.labels(result.value).inc()
        if result is CheckResult.MISMATCH:
            log.error("local book differs from REST", market=ticker, detail=detail)
        return result

    # ----------------------------------------------------------------- bus

    async def _publish(self, payload: Payload) -> None:
        await self._publisher.publish(
            new_envelope(payload, source=Source.INGESTER, mode=self.mode, ts=self._clock())
        )


# Streams this service writes, for documentation and tests.
PUBLISHES = (Stream.MD_BOOKS, Stream.MD_TRADES, Stream.MD_STATUS, Stream.SYS_HEARTBEATS)
