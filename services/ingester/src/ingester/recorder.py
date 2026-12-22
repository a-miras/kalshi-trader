"""Buffers order book rows and writes them in batches (ADR 0009).

Adding a row never waits for the database, so recording can't slow down book
handling. Snapshots and changes share one buffer and each batch is one
transaction, so a crash can only lose the newest rows, never some in the middle.
"""

from __future__ import annotations

import asyncio
import contextlib

from common.book_history import BookDelta, BookSnapshot
from ingester.metrics import Metrics
from ingester.store import MarketDataStore

__all__ = ["BATCH_ROWS", "MAX_UNSAVED_ROWS", "BookRecorder", "RecorderOverflow"]

BATCH_ROWS = 500
"""Write early once this many rows are waiting."""
MAX_UNSAVED_ROWS = 100_000
"""Give up beyond this: the database isn't keeping up."""


class RecorderOverflow(RuntimeError):
    """Too many rows are waiting. The service stops rather than lose rows silently."""


class BookRecorder:
    def __init__(
        self,
        store: MarketDataStore,
        metrics: Metrics,
        *,
        batch_rows: int = BATCH_ROWS,
        max_unsaved_rows: int = MAX_UNSAVED_ROWS,
    ) -> None:
        self._store = store
        self._metrics = metrics
        self._batch_rows = batch_rows
        self._max_unsaved_rows = max_unsaved_rows
        self._rows: list[BookSnapshot | BookDelta] = []
        self._full = asyncio.Event()
        self._writing = asyncio.Lock()

    def add(self, row: BookSnapshot | BookDelta) -> None:
        """Queue one row, in the order it happened."""
        if len(self._rows) >= self._max_unsaved_rows:
            raise RecorderOverflow(f"{len(self._rows)} order book rows are waiting to be stored")
        self._rows.append(row)
        self._metrics.unsaved_rows.set(len(self._rows))
        if len(self._rows) >= self._batch_rows:
            self._full.set()

    async def run(self, interval: float) -> None:
        """Write every ``interval`` seconds, or sooner when a batch is full."""
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._full.wait(), interval)
            await self.flush()

    async def flush(self) -> None:
        """Write everything queued so far. Rows leave the queue only once stored."""
        async with self._writing:
            self._full.clear()
            batch = list(self._rows)
            if not batch:
                return
            snapshots = [row for row in batch if isinstance(row, BookSnapshot)]
            deltas = [row for row in batch if isinstance(row, BookDelta)]
            await self._store.save_history(snapshots, deltas)
            del self._rows[: len(batch)]
            self._metrics.unsaved_rows.set(len(self._rows))
            self._metrics.snapshots.inc(len(snapshots))
            self._metrics.deltas.inc(len(deltas))
