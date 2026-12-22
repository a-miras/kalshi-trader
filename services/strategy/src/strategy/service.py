"""The strategy service: feeds a :class:`StrategyRunner` from the event bus.

One loop reads ``model.predictions`` and ``md.books``, so nothing runs at the same
time and a decision never sees half an update. When it falls behind, only the
newest book of each market is used.

Books from before the start are not read. Predictions are: they come from the
``predictions`` table.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from redis.asyncio import Redis

from common.bus import Publisher, decode_entry
from common.enums import Source, Stream
from common.events import Book, Envelope, Heartbeat, Prediction, new_envelope
from common.logs import get_logger
from strategy.config import StrategySettings
from strategy.runner import StrategyRunner

__all__ = ["StrategyService"]

log = get_logger(__name__)

BATCH = 1000
RETRY_SECONDS = 1.0
START = "0-0"


class StrategyService:
    """Runs until :meth:`stop` is called."""

    def __init__(
        self,
        *,
        runner: StrategyRunner,
        redis: Redis,
        publisher: Publisher,
        config: StrategySettings,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.runner = runner
        self._redis = redis
        self._publisher = publisher
        self._config = config
        self._sleep = sleep
        self._stop = asyncio.Event()
        self._instance = socket.gethostname()
        self._started_at = runner.clock()
        self._problem: str | None = "starting"
        self._positions: dict[str, str] = {}
        """The last entry read from each stream."""
        self._refresh_due = runner.clock()

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        """Run until stopped. A loop that dies stops the service."""
        tasks = [asyncio.create_task(self._decide()), asyncio.create_task(self._beat())]
        stopped = asyncio.create_task(self._stop.wait())
        try:
            done, _ = await asyncio.wait([stopped, *tasks], return_when=asyncio.FIRST_COMPLETED)
            for task in done - {stopped}:
                task.result()
        finally:
            for task in (stopped, *tasks):
                task.cancel()
            for task in (stopped, *tasks):
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    async def _decide(self) -> None:
        while True:
            try:
                if not self._positions:
                    await self.start()
                await self.step()
                self._problem = None
            except Exception as exc:
                self._problem = f"not deciding: {type(exc).__name__}"
                self.runner.metrics.errors.labels("loop").inc()
                log.error("strategy loop failed; retrying", exc_info=True)
                await self._sleep(RETRY_SECONDS)

    async def start(self) -> None:
        """Note where the streams end, then load stored predictions. In that order, a
        prediction made in between is read twice instead of never."""
        ends = {}
        for stream in (Stream.MODEL_PREDICTIONS, Stream.MD_BOOKS):
            newest: Any = await self._redis.xrevrange(stream.value, count=1)
            ends[stream.value] = _text(newest[0][0]) if newest else START
        await self.runner.load()
        self._positions = ends

    async def step(self) -> None:
        """Refresh if due, then read and handle one batch (or wait briefly for one)."""
        now = self.runner.clock()
        if now >= self._refresh_due:
            await self.runner.refresh()
            self._refresh_due = now + timedelta(seconds=self._config.refresh_interval)
            for ticker in self.runner.waiting():
                await self._guarded("prediction", self._waiting(ticker))
        block = max(int(self._config.refresh_interval * 1000), 1)
        streams: dict[Any, Any] = dict(self._positions)
        result: Any = await self._redis.xread(streams, count=BATCH, block=block)
        predictions: list[Envelope[Prediction]] = []
        books: dict[str, Book] = {}
        for stream, entries in result or []:
            for entry_id, fields in entries:
                envelope = self._decode(fields)
                if envelope is None:
                    pass
                elif isinstance(envelope.payload, Prediction):
                    predictions.append(envelope)
                elif isinstance(envelope.payload, Book):
                    books[envelope.payload.market_ticker] = envelope.payload
                self._positions[_text(stream)] = _text(entry_id)
        for envelope in predictions:
            await self._guarded("prediction", self._prediction(envelope))
        for book in books.values():
            await self._guarded("book", self._book(book))

    async def _prediction(self, envelope: Envelope[Prediction]) -> None:
        await self.runner.on_prediction(envelope)
        self._refresh_due = self.runner.clock()  # load its market and act on it now

    async def _waiting(self, ticker: str) -> None:
        await self._publish(await self.runner.consider(ticker))

    async def _book(self, book: Book) -> None:
        await self._publish(await self.runner.on_book(book))

    async def _guarded(self, where: str, work: Awaitable[None]) -> None:
        """One bad market must not stop the others."""
        try:
            await work
        except Exception:
            self.runner.metrics.errors.labels(where).inc()
            log.error("could not be handled", where=where, exc_info=True)

    def _decode(self, fields: Any) -> Envelope[Any] | None:
        try:
            envelope = decode_entry(fields or {})
        except ValueError:
            self.runner.metrics.errors.labels("decode").inc()
            return None
        return envelope if envelope.mode is self.runner.mode else None

    async def _publish(self, events: list[Envelope[Any]]) -> None:
        for event in events:
            await self._publisher.publish(event)

    # ----------------------------------------------------------------- heartbeat

    async def _beat(self) -> None:
        while True:
            try:
                await self.heartbeat()
            except Exception as exc:
                log.error("heartbeat not sent", error=repr(exc))
            await self._sleep(self._config.heartbeat_interval)

    async def heartbeat(self) -> None:
        beat = Heartbeat(
            service=Source.STRATEGY,
            instance=self._instance,
            started_at=self._started_at,
            status="degraded" if self._problem else "ok",
            detail=self._problem or "deciding",
        )
        await self._publisher.publish(
            new_envelope(
                beat, source=Source.STRATEGY, mode=self.runner.mode, ts=self.runner.clock()
            )
        )


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value
