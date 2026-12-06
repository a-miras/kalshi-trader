"""Compare local order books with Kalshi's REST snapshots (WP1.1 acceptance).

The WebSocket and REST views aren't taken at the same instant, so a book that
changes between the two reads can differ briefly. A mismatch is therefore
re-checked after a short delay with fresh copies of both, and only counts if it
persists.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum

from common.enums import Side
from common.money import Price
from kalshi_client.models import RestOrderbook
from kalshi_client.orderbook import LocalOrderbook

__all__ = ["BookCheck", "CheckResult", "CheckStats", "compare_books", "diff_books"]

Levels = dict[Price, Decimal]


class CheckResult(StrEnum):
    MATCH = "match"
    MISMATCH = "mismatch"
    SKIPPED = "skipped"  # local book not synced (resyncing or reconnecting)


@dataclass
class CheckStats:
    """Running totals, for logs, metrics and the ``verify`` command's exit code."""

    match: int = 0
    mismatch: int = 0
    skipped: int = 0
    mismatches: list[str] = field(default_factory=list)
    """Short descriptions of the last mismatches (kept to 20)."""

    def add(self, result: CheckResult, detail: str | None = None) -> None:
        setattr(self, result.value, getattr(self, result.value) + 1)
        if result is CheckResult.MISMATCH and detail:
            self.mismatches = [*self.mismatches[-19:], detail]

    @property
    def checked(self) -> int:
        return self.match + self.mismatch

    def summary(self) -> str:
        rate = f"{self.match / self.checked:.2%}" if self.checked else "n/a"
        return (
            f"{self.checked} checks: {self.match} matched, {self.mismatch} mismatched "
            f"({rate} match rate); {self.skipped} skipped while resyncing"
        )


def _local(book: LocalOrderbook) -> dict[Side, Levels]:
    return {side: dict(book.bids(side)) for side in (Side.YES, Side.NO)}


def _rest(book: RestOrderbook) -> dict[Side, Levels]:
    return {
        Side.YES: {level.price: level.count for level in book.yes if level.count != 0},
        Side.NO: {level.price: level.count for level in book.no if level.count != 0},
    }


def diff_books(local: LocalOrderbook, rest: RestOrderbook) -> list[str]:
    """Differences as ``"yes 0.4200: local 10.00, rest 12.00"``; empty when equal."""
    ours, theirs = _local(local), _rest(rest)
    out: list[str] = []
    for side in (Side.YES, Side.NO):
        for price in sorted(ours[side].keys() | theirs[side].keys(), reverse=True):
            a, b = ours[side].get(price), theirs[side].get(price)
            if a != b:
                out.append(f"{side} {price}: local {a}, rest {b}")
    return out


def compare_books(local: LocalOrderbook, rest: RestOrderbook) -> bool:
    return not diff_books(local, rest)


@dataclass
class BookCheck:
    """One check of one market: compare, and on a mismatch wait and compare again."""

    fetch: Callable[[str], Awaitable[RestOrderbook]]
    sleep: Callable[[float], Awaitable[None]]
    retry_delay: float

    async def run(self, book: LocalOrderbook) -> tuple[CheckResult, str | None]:
        diff: list[str] = []
        for attempt in range(2):
            if attempt:
                await self.sleep(self.retry_delay)
            if not book.synced:
                return CheckResult.SKIPPED, None
            diff = diff_books(book, await self.fetch(book.market_ticker))
            if not diff:
                return CheckResult.MATCH, None
        return CheckResult.MISMATCH, f"{book.market_ticker}: " + "; ".join(diff[:5])
