"""The execution service: the order manager on the event bus.

* **Approvals** (``risk.approved``, consumer group ``execution``): each becomes one
  order. An entry is acknowledged once its order is saved and published; if the
  service stops in between, it is read again and the existing order is found.
* **Market data** (``md.books`` and ``md.trades``, paper mode only): feeds the
  fill simulator, in the order it arrived.
* **Monitor**: every second, follows the kill switch and each working order.
* **Sweep** (Kalshi only): looks for orders that should not be there.
* **Heartbeat**: ``degraded`` while something isn't working.

Stopping the service cancels its resting orders.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import Awaitable, Callable
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from common.bus import Publisher, decode_entry
from common.enums import Source, Stream
from common.events import Book, Envelope, Heartbeat, IntentApproved, PublicTrade, new_envelope
from common.logs import get_logger
from execution.config import ExecutionSettings
from execution.manager import OrderManager
from execution.paper import PaperExchange

__all__ = ["GROUP", "ExecutionService"]

log = get_logger(__name__)

GROUP = "execution"
CONSUMER = "execution-1"
"""A fixed name, so a restarted service finds the entries it hadn't finished."""
BLOCK_MS = 1000
BATCH = 50
RETRY_SECONDS = 1.0
SHUTDOWN_SECONDS = 8.0
"""Docker kills a container 10 seconds after asking it to stop."""


class ExecutionService:
    """Runs an :class:`OrderManager` until :meth:`stop` is called."""

    def __init__(
        self,
        *,
        manager: OrderManager,
        redis: Redis,
        publisher: Publisher,
        config: ExecutionSettings,
        paper: PaperExchange | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.manager = manager
        self._redis = redis
        self._publisher = publisher
        self._config = config
        self._paper = paper
        self._sleep = sleep
        self._stop = asyncio.Event()
        self._instance = socket.gethostname()
        self._started_at = manager.clock()
        self._problems: dict[str, str] = {"monitor": "not checked yet"}
        self._market_position: dict[str, str] = {}

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        """Run every loop until stopped, then cancel our resting orders."""
        # Before anything new is placed: what did the last run leave behind?
        await self.monitor()
        tasks = [
            asyncio.create_task(self._loop("approvals", self._approvals)),
            asyncio.create_task(self._every(self._config.monitor_interval, self.monitor)),
            asyncio.create_task(self._every(self._config.heartbeat_interval, self.heartbeat)),
        ]
        if self._paper is not None:
            tasks.append(asyncio.create_task(self._loop("market", self._market)))
        else:
            tasks.append(asyncio.create_task(self._every(self._config.sweep_interval, self.sweep)))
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
            await self._shutdown()

    async def _shutdown(self) -> None:
        try:
            async with asyncio.timeout(SHUTDOWN_SECONDS):
                await self._publish(
                    await self.manager.cancel_all("the execution service stopped", everything=False)
                )
        except Exception as exc:
            log.error("resting orders may be left; run cancel-all", error=repr(exc))

    async def _loop(self, name: str, body: Callable[[], Awaitable[None]]) -> None:
        """Run ``body`` forever, restarting it after an error."""
        while True:
            try:
                await body()
            except Exception as exc:
                self._problems[name] = f"{name}: {type(exc).__name__}"
                self.manager.metrics.errors.labels(name).inc()
                log.error("execution loop failed; retrying", loop=name, exc_info=True)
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

    # ----------------------------------------------------------------- approvals

    async def _approvals(self) -> None:
        with contextlib.suppress(ResponseError):  # the group already exists
            await self._redis.xgroup_create(
                Stream.RISK_APPROVED.value, GROUP, id="0", mkstream=True
            )
        # Entries read but not acknowledged before a restart or an error come first.
        while await self.process("0"):
            pass
        while True:
            await self.process(">")
            self._problems.pop("approvals", None)

    async def process(self, start: str) -> int:
        """Read, place and acknowledge one batch. Returns how many entries it had."""
        result: Any = await self._redis.xreadgroup(
            GROUP, CONSUMER, {Stream.RISK_APPROVED.value: start}, count=BATCH, block=BLOCK_MS
        )
        handled = 0
        for _, entries in result or []:
            for entry_id, fields in entries:
                envelope = self._decode(fields)
                if envelope is not None and isinstance(envelope.payload, IntentApproved):
                    # A failure propagates: the entry stays pending and is read again.
                    await self._publish(await self.manager.approve(envelope))
                await self._redis.xack(Stream.RISK_APPROVED.value, GROUP, entry_id)
                handled += 1
        return handled

    def _decode(self, fields: Any) -> Envelope[Any] | None:
        try:
            envelope = decode_entry(fields or {})
        except ValueError as exc:
            self.manager.metrics.errors.labels("decode").inc()
            log.error("unreadable entry dropped", error=repr(exc))
            return None
        return envelope if envelope.mode is self.manager.mode else None

    # ----------------------------------------------------------------- market data (paper)

    async def _market(self) -> None:
        if not self._market_position:
            # Only what happens from now on can fill an order placed from now on.
            for stream in (Stream.MD_BOOKS, Stream.MD_TRADES):
                newest: Any = await self._redis.xrevrange(stream.value, count=1)
                self._market_position[stream.value] = _text(newest[0][0]) if newest else "0-0"
        while True:
            await self.market_step()
            self._problems.pop("market", None)

    async def market_step(self) -> None:
        """Read one batch of books and trades and run it through the simulator."""
        assert self._paper is not None
        await self._publish(await self.manager.flush())
        streams: dict[Any, Any] = dict(self._market_position)
        result: Any = await self._redis.xread(streams, count=1000, block=BLOCK_MS)
        reports = []
        for stream, entries in result or []:
            for entry_id, fields in entries:
                self._market_position[_text(stream)] = _text(entry_id)
                envelope = self._decode(fields)
                if envelope is None:
                    continue
                if isinstance(envelope.payload, Book):
                    self._paper.on_book(envelope.payload)
                elif isinstance(envelope.payload, PublicTrade):
                    reports += self._paper.on_trade(envelope.payload)
        await self._publish(await self.manager.record(reports))

    # ----------------------------------------------------------------- periodic

    async def monitor(self) -> None:
        try:
            events, problem = await self.manager.monitor()
        except Exception as exc:
            self.manager.metrics.errors.labels("monitor").inc()
            self._problems["monitor"] = f"orders not checked: {type(exc).__name__}"
            log.error("orders not checked", error=repr(exc))
            return
        if problem is None:
            self._problems.pop("monitor", None)
        else:
            self._problems["monitor"] = problem
        await self._publish(events)

    async def sweep(self) -> None:
        try:
            events = await self.manager.sweep()
        except Exception as exc:
            self.manager.metrics.errors.labels("sweep").inc()
            self._problems["sweep"] = f"sweep: {type(exc).__name__}"
            log.error("sweep failed", error=repr(exc))
            return
        self._problems.pop("sweep", None)
        await self._publish(events)

    async def heartbeat(self) -> None:
        detail = "; ".join(v for _, v in sorted(self._problems.items()))
        beat = Heartbeat(
            service=Source.EXECUTION,
            instance=self._instance,
            started_at=self._started_at,
            status="degraded" if detail else "ok",
            detail=detail or "following orders",
        )
        await self._publisher.publish(
            new_envelope(
                beat, source=Source.EXECUTION, mode=self.manager.mode, ts=self.manager.clock()
            )
        )


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value
