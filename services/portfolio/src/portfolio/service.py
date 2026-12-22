"""The portfolio service: the tracker on the event bus.

* **Tracking**: refreshes every ``refresh_interval`` and as soon as a fill is
  published, and checks the records every ``check_interval``.
* **Fills** (``exec.fills``): only a hint to look now. The ``fills`` table is the
  record, so a lost event costs seconds, not correctness.
* **Order books** (``md.books``): the newest price of each market.
* **Heartbeat**: ``degraded`` while something isn't working.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from redis.asyncio import Redis

from common.bus import Publisher, decode_entry
from common.enums import Source, Stream
from common.events import Book, Envelope, Fill, Heartbeat, new_envelope
from common.logs import get_logger
from portfolio.config import PortfolioSettings
from portfolio.tracker import StartingCashError, Tracker

__all__ = ["PortfolioService"]

log = get_logger(__name__)

BLOCK_MS = 1000
RETRY_SECONDS = 1.0
STEP_TIMEOUT = 60.0
"""Longest a check may take. The risk engine accepts figures up to 5 minutes old."""


class PortfolioService:
    """Runs a :class:`Tracker` until :meth:`stop` is called."""

    def __init__(
        self,
        *,
        tracker: Tracker,
        redis: Redis,
        publisher: Publisher,
        config: PortfolioSettings,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.tracker = tracker
        self._redis = redis
        self._publisher = publisher
        self._config = config
        self._sleep = sleep
        self._stop = asyncio.Event()
        self._new_fill = asyncio.Event()
        self._checked_at: datetime | None = None
        self._instance = socket.gethostname()
        self._started_at = tracker.clock()
        self._problems: dict[str, str] = {}

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        """Run every loop until stopped."""
        tasks = [
            asyncio.create_task(self._loop("tracking", self._track)),
            asyncio.create_task(self._loop("market", self._market)),
            asyncio.create_task(self._every(self._config.heartbeat_interval, self.heartbeat)),
        ]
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

    async def _loop(self, name: str, body: Callable[[], Awaitable[None]]) -> None:
        """Run ``body`` forever, restarting it after an error."""
        while True:
            try:
                await body()
            except StartingCashError:
                raise  # only a person can fix the setting
            except Exception as exc:
                self._problems[name] = f"{name}: {type(exc).__name__}"
                self.tracker.metrics.errors.labels(name).inc()
                log.error("portfolio loop failed; retrying", loop=name, exc_info=True)
                await self._sleep(RETRY_SECONDS)

    async def _every(self, interval: float, action: Callable[[], Awaitable[None]]) -> None:
        while True:
            try:
                await action()
            except Exception as exc:
                log.error("periodic task failed", error=repr(exc))
            await self._sleep(interval)

    async def _publish(self, events: list[Envelope[Any]]) -> None:
        for event in events:
            await self._publisher.publish(event)

    # ----------------------------------------------------------------- tracking

    async def _track(self) -> None:
        while True:
            self._new_fill.clear()
            await self.step()
            self._problems.pop("tracking", None)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._new_fill.wait(), self._config.refresh_interval)

    async def step(self) -> None:
        """Refresh, and check the records if it is time to."""
        async with asyncio.timeout(STEP_TIMEOUT):
            events = await self.tracker.refresh()
        await self._publish(events)
        now = self.tracker.clock()
        every = timedelta(seconds=self._config.check_interval)
        if self._checked_at is not None and now - self._checked_at < every:
            return
        self._checked_at = now
        trusted = self.tracker.trusted
        async with asyncio.timeout(STEP_TIMEOUT):
            events = await self.tracker.check()
        await self._publish(events)
        if self.tracker.trusted and not trusted:
            await self._publish(await self.tracker.refresh())  # saves the account value now

    # ----------------------------------------------------------------- bus

    async def _market(self) -> None:
        # Only news: the last recorded prices and all fills are in the database.
        last: dict[Any, Any] = {Stream.MD_BOOKS.value: "$", Stream.EXEC_FILLS.value: "$"}
        while True:
            result: Any = await self._redis.xread(last, count=1000, block=BLOCK_MS)
            self._problems.pop("market", None)
            for stream, entries in result or []:
                for entry_id, fields in entries:
                    last[_text(stream)] = entry_id
                    self._note(fields)

    def _note(self, fields: Any) -> None:
        try:
            envelope = decode_entry(fields)
        except ValueError:
            self.tracker.metrics.errors.labels("decode").inc()
            return
        if envelope.mode is not self.tracker.mode:
            return
        if isinstance(envelope.payload, Book):
            self.tracker.note_book(envelope.payload)
        elif isinstance(envelope.payload, Fill):
            self._new_fill.set()

    # ----------------------------------------------------------------- heartbeat

    async def heartbeat(self) -> None:
        problems = self._problems | self.tracker.problems
        detail = "; ".join(v for _, v in sorted(problems.items()))
        beat = Heartbeat(
            service=Source.PORTFOLIO,
            instance=self._instance,
            started_at=self._started_at,
            status="degraded" if detail else "ok",
            detail=detail or "figures up to date",
        )
        await self._publisher.publish(
            new_envelope(
                beat, source=Source.PORTFOLIO, mode=self.tracker.mode, ts=self.tracker.clock()
            )
        )


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value
