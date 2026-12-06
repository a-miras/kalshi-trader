"""A local copy of one market's order book, kept from snapshots and deltas.

Kalshi's book has bids only, on two sides: YES bids and NO bids, each at its own
side's price (we subscribe with ``use_yes_price=false``). The best YES ask is
$1 minus the best NO bid, and vice versa.

Counts are exact ``Decimal`` (fractional contracts are allowed). A delta that
would take a level below zero means the copy is out of sync and raises
:class:`~kalshi_client.errors.OrderbookInconsistent`; the caller must resync.

Ordering uses Kalshi's exchange ``clock`` (the same on every connection). A
snapshot includes every change with a clock at or below its own, and Kalshi can
deliver a snapshot slightly out of order with the market's deltas:

* deltas that arrive while we wait for a snapshot are buffered, and the ones
  newer than the snapshot are replayed on top of it (dropping them would leave
  the book stale until the next snapshot);
* deltas at or below the snapshot's clock are already included and are ignored.

One exchange event can change several levels (an amended quote moves a count
from one price to another, a trade takes liquidity on both sides), and every
delta from that event carries the same clock. So once the book is live, deltas
are applied in ``seq`` order and only the snapshot's clock is used to skip
changes: comparing against the newest delta's clock would drop the second
delta of every such event and leave the book off by that count.
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal

from common.enums import Side
from common.money import Price
from kalshi_client.errors import OrderbookInconsistent

__all__ = ["MAX_PENDING_DELTAS", "LocalOrderbook"]

Level = tuple[Price, Decimal]
MAX_PENDING_DELTAS = 10_000
"""Deltas buffered while waiting for a snapshot; more means something is wrong."""

_Pending = tuple[Side, Price, Decimal, int]


class LocalOrderbook:
    """Order book for one market. Not thread-safe; owned by one task."""

    __slots__ = ("_bids", "_pending", "clock", "market_ticker", "snapshot_clock", "synced")

    def __init__(self, market_ticker: str) -> None:
        self.market_ticker = market_ticker
        self._bids: dict[Side, dict[Price, Decimal]] = {Side.YES: {}, Side.NO: {}}
        self._pending: list[_Pending] = []
        self.synced = False
        """True once a snapshot has been applied and no gap has been seen since."""
        self.clock: int | None = None
        """Exchange clock of the newest change in this book, if Kalshi sent one."""
        self.snapshot_clock: int | None = None
        """Exchange clock of the last snapshot: changes at or below it are already in."""

    def apply_snapshot(
        self, yes: Iterable[Level], no: Iterable[Level], clock: int | None = None
    ) -> int:
        """Replace the whole book, then replay buffered deltas newer than ``clock``.

        Zero-count levels are dropped. Returns how many buffered deltas were replayed.
        """
        self._bids = {
            Side.YES: {price: count for price, count in yes if count != 0},
            Side.NO: {price: count for price, count in no if count != 0},
        }
        for side, levels in self._bids.items():
            if any(count < 0 for count in levels.values()):
                raise OrderbookInconsistent(f"negative count in {side} snapshot")
        self.clock = clock
        self.snapshot_clock = clock
        pending, self._pending = self._pending, []
        self.synced = True
        replayed = 0
        if clock is None:
            return replayed  # can't tell which buffered deltas are newer
        for side, price, delta, delta_clock in sorted(pending, key=lambda d: d[3]):
            if self.apply_delta(side, price, delta, delta_clock):
                replayed += 1
        return replayed

    def buffer_delta(self, side: Side, price: Price, delta: Decimal, clock: int | None) -> None:
        """Keep a delta that arrived before this book's snapshot, to replay after it.

        Deltas without a clock can't be ordered against the snapshot and are dropped.
        """
        if self.synced:
            raise RuntimeError("buffer_delta is only for a book waiting for its snapshot")
        if clock is None:
            return
        if len(self._pending) >= MAX_PENDING_DELTAS:
            self._pending.clear()
            raise OrderbookInconsistent(
                f"{self.market_ticker}: over {MAX_PENDING_DELTAS} deltas before a snapshot"
            )
        self._pending.append((side, price, delta, clock))

    def apply_delta(
        self, side: Side, price: Price, delta: Decimal, clock: int | None = None
    ) -> bool:
        """Change the resting count at one price level by ``delta`` (may be negative).

        Returns False, changing nothing, if the last snapshot already includes this
        change (its ``clock`` is at or below the snapshot's). Deltas sharing a clock
        are all applied: they are separate changes from one exchange event.
        """
        if clock is not None and self.snapshot_clock is not None and clock <= self.snapshot_clock:
            return False
        levels = self._bids[side]
        new = levels.get(price, Decimal(0)) + delta
        if new < 0:
            self.synced = False
            raise OrderbookInconsistent(
                f"{self.market_ticker} {side} {price}: count would be {new}"
            )
        if new == 0:
            levels.pop(price, None)
        else:
            levels[price] = new
        if clock is not None and (self.clock is None or clock > self.clock):
            self.clock = clock
        return True

    def mark_unsynced(self) -> None:
        """Stop trusting the book until the next snapshot. Buffered deltas are dropped:
        they belong to the previous state."""
        self.synced = False
        self._pending.clear()

    def bids(self, side: Side) -> list[Level]:
        """Bid levels for ``side``, best (highest) first."""
        return sorted(self._bids[side].items(), key=lambda level: level[0], reverse=True)

    def best_bid(self, side: Side) -> Price | None:
        levels = self._bids[side]
        return max(levels) if levels else None

    def best_ask(self, side: Side) -> Price | None:
        """Cheapest price to buy ``side``: $1 minus the best bid on the other side."""
        other = Side.NO if side is Side.YES else Side.YES
        best = self.best_bid(other)
        return best.complement() if best is not None else None

    def __repr__(self) -> str:
        return (
            f"LocalOrderbook({self.market_ticker!r}, synced={self.synced}, "
            f"yes={len(self._bids[Side.YES])} levels, no={len(self._bids[Side.NO])} levels)"
        )
