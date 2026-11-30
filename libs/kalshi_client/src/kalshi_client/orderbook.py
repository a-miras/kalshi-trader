"""A local copy of one market's order book, kept from snapshots and deltas.

Kalshi's book has bids only, on two sides: YES bids and NO bids, each at its own
side's price (we subscribe with ``use_yes_price=false``). The best YES ask is
$1 minus the best NO bid, and vice versa.

Counts are exact ``Decimal`` (fractional contracts are allowed). A delta that
would take a level below zero means the copy is out of sync and raises
:class:`~kalshi_client.errors.OrderbookInconsistent`; the caller must resync.
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal

from common.enums import Side
from common.money import Price
from kalshi_client.errors import OrderbookInconsistent

__all__ = ["LocalOrderbook"]

Level = tuple[Price, Decimal]


class LocalOrderbook:
    """Order book for one market. Not thread-safe; owned by one task."""

    __slots__ = ("_bids", "market_ticker", "synced")

    def __init__(self, market_ticker: str) -> None:
        self.market_ticker = market_ticker
        self._bids: dict[Side, dict[Price, Decimal]] = {Side.YES: {}, Side.NO: {}}
        self.synced = False
        """True once a snapshot has been applied and no gap has been seen since."""

    def apply_snapshot(self, yes: Iterable[Level], no: Iterable[Level]) -> None:
        """Replace the whole book. Zero-count levels are dropped."""
        self._bids = {
            Side.YES: {price: count for price, count in yes if count != 0},
            Side.NO: {price: count for price, count in no if count != 0},
        }
        for side, levels in self._bids.items():
            if any(count < 0 for count in levels.values()):
                raise OrderbookInconsistent(f"negative count in {side} snapshot")
        self.synced = True

    def apply_delta(self, side: Side, price: Price, delta: Decimal) -> None:
        """Change the resting count at one price level by ``delta`` (may be negative)."""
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

    def mark_unsynced(self) -> None:
        self.synced = False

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
