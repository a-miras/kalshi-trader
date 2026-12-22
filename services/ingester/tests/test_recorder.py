"""The buffer between the order book stream and the database."""

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from common.book_history import BookDelta, BookSnapshot
from common.enums import Side
from common.money import Price
from ingester.metrics import Metrics
from ingester.recorder import BookRecorder, RecorderOverflow
from ingester.store import InMemoryStore

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


def _delta(seq: int) -> BookDelta:
    at = NOW + timedelta(seconds=seq)
    return BookDelta("T", at, seq, Side.YES, Price("0.42"), Decimal(1))


class FlakyStore(InMemoryStore):
    """Can fail, and lets a test add rows while a write is in progress."""

    def __init__(self) -> None:
        super().__init__()
        self.fail = False
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def save_history(
        self, snapshots: Sequence[BookSnapshot], deltas: Sequence[BookDelta]
    ) -> None:
        self.started.set()
        await self.release.wait()
        if self.fail:
            raise ConnectionError("down")
        await super().save_history(snapshots, deltas)


def test_rows_added_during_a_write_go_in_the_next_one() -> None:
    async def scenario() -> None:
        store = FlakyStore()
        recorder = BookRecorder(store, Metrics())
        store.release.clear()
        recorder.add(_delta(1))
        write = asyncio.create_task(recorder.flush())
        await store.started.wait()
        recorder.add(_delta(2))
        store.release.set()
        await write
        assert [d.seq for d in store.deltas] == [1]
        await recorder.flush()
        assert [d.seq for d in store.deltas] == [1, 2]

    asyncio.run(scenario())


def test_a_failed_or_canceled_write_keeps_its_rows() -> None:
    async def scenario() -> None:
        store = FlakyStore()
        recorder = BookRecorder(store, Metrics())
        recorder.add(_delta(1))
        store.fail = True
        with pytest.raises(ConnectionError):
            await recorder.flush()
        store.fail = False

        store.started.clear()
        store.release.clear()
        write = asyncio.create_task(recorder.flush())
        await store.started.wait()
        write.cancel()
        with pytest.raises(asyncio.CancelledError):
            await write
        store.release.set()

        await recorder.flush()
        assert [d.seq for d in store.deltas] == [1]

    asyncio.run(scenario())


def test_a_full_batch_is_written_without_waiting_for_the_timer() -> None:
    async def scenario() -> None:
        store = InMemoryStore()
        recorder = BookRecorder(store, Metrics(), batch_rows=3)
        task = asyncio.create_task(recorder.run(interval=3600))
        for seq in range(3):
            recorder.add(_delta(seq))
        for _ in range(100):
            if store.deltas:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        assert [d.seq for d in store.deltas] == [0, 1, 2]

    asyncio.run(scenario())


def test_overflow_raises_instead_of_dropping_rows() -> None:
    recorder = BookRecorder(InMemoryStore(), Metrics(), max_unsaved_rows=2)
    recorder.add(_delta(1))
    recorder.add(_delta(2))
    with pytest.raises(RecorderOverflow):
        recorder.add(_delta(3))
