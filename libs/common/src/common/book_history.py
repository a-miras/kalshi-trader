"""Recorded order books: the stored rows, and how to replay them (ADR 0009). No I/O.

``orderbook_snapshots`` holds whole books and ``orderbook_deltas`` every change in
between. :func:`replay_book` turns one market's rows back into the books that were
live at the time, and says how long each one can be trusted.
"""

from __future__ import annotations

import heapq
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from common.enums import Side, SnapshotOrigin
from common.events import Book, PriceLevel
from common.money import Count, Price

__all__ = ["BookDelta", "BookHistoryError", "BookSnapshot", "BookState", "replay_book"]

Levels = dict[Side, dict[Price, Decimal]]


class BookHistoryError(ValueError):
    """The recorded rows contradict each other, so the history can't be trusted."""


@dataclass(frozen=True, slots=True)
class BookSnapshot:
    """A whole book, as stored in ``orderbook_snapshots``."""

    book: Book
    origin: SnapshotOrigin

    @property
    def received_ts(self) -> datetime:
        return self.book.received_ts


@dataclass(frozen=True, slots=True)
class BookDelta:
    """One change to one price level, as stored in ``orderbook_deltas``."""

    market_ticker: str
    received_ts: datetime
    seq: int
    side: Side
    price: Price
    delta: Decimal
    clock: int | None = None
    exchange_ts: datetime | None = None


@dataclass(frozen=True, slots=True)
class BookState:
    """A book and the time it is known to have been correct.

    It applies from ``book.received_ts`` until ``known_until``. Normally that is
    the next row. Before a gap in the recording, or at its end, it is
    ``book.received_ts`` itself: what happened afterwards is unknown, so nothing
    should trade on this book past that moment.
    """

    book: Book
    known_until: datetime


def replay_book(
    snapshots: Iterable[BookSnapshot], deltas: Iterable[BookDelta]
) -> Iterator[BookState]:
    """The books of one market, oldest first.

    Both inputs must be ordered by ``received_ts``. Changes before the first
    snapshot are skipped, since there is no book to apply them to. Raises
    :class:`BookHistoryError` if the changes don't lead to the next timer snapshot.
    """
    levels: Levels | None = None
    current: Book | None = None
    rows: Iterator[BookSnapshot | BookDelta] = heapq.merge(
        snapshots, deltas, key=lambda r: r.received_ts
    )
    for row in rows:
        if isinstance(row, BookSnapshot):
            book = row.book
            fresh = _levels(book)
            if row.origin is SnapshotOrigin.TIMER and levels is not None and fresh != levels:
                raise BookHistoryError(
                    f"{book.market_ticker}: recorded changes don't lead to the snapshot"
                    f" at {book.received_ts.isoformat()}"
                )
            gap = row.origin is SnapshotOrigin.EXCHANGE
            levels = fresh
        else:
            if levels is None or current is None:
                continue
            _apply(levels, row)
            book, gap = _book(levels, row), False
        if current is not None:
            if book.market_ticker != current.market_ticker:
                raise BookHistoryError("replay one market at a time")
            yield BookState(current, current.received_ts if gap else book.received_ts)
        current = book
    if current is not None:
        yield BookState(current, current.received_ts)


def _levels(book: Book) -> Levels:
    return {
        Side.YES: {level.price: level.count.value for level in book.yes_bids},
        Side.NO: {level.price: level.count.value for level in book.no_bids},
    }


def _apply(levels: Levels, row: BookDelta) -> None:
    side = levels[row.side]
    count = side.get(row.price, Decimal(0)) + row.delta
    if count < 0:
        raise BookHistoryError(
            f"{row.market_ticker}: {row.side} {row.price} would hold {count} contracts"
            f" at {row.received_ts.isoformat()}"
        )
    if count == 0:
        side.pop(row.price, None)
    else:
        side[row.price] = count


def _book(levels: Levels, row: BookDelta) -> Book:
    def best_first(side: Side) -> tuple[PriceLevel, ...]:
        return tuple(
            PriceLevel(price=price, count=Count(count))
            for price, count in sorted(levels[side].items(), reverse=True)
        )

    return Book(
        market_ticker=row.market_ticker,
        seq=row.seq,
        yes_bids=best_first(Side.YES),
        no_bids=best_first(Side.NO),
        exchange_ts=row.exchange_ts,
        received_ts=row.received_ts,
    )
