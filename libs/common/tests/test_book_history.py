"""Replaying recorded order books (ADR 0009)."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from common.book_history import BookDelta, BookHistoryError, BookSnapshot, replay_book
from common.enums import Side, SnapshotOrigin
from common.events import Book, PriceLevel
from common.money import Count, Price

START = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
EXCHANGE, TIMER = SnapshotOrigin.EXCHANGE, SnapshotOrigin.TIMER


def at(second: int) -> datetime:
    return START + timedelta(seconds=second)


def snapshot(
    second: int, yes: dict[str, str], origin: SnapshotOrigin = EXCHANGE, ticker: str = "T"
) -> BookSnapshot:
    levels = tuple(
        PriceLevel(price=Price(p), count=Count(c)) for p, c in sorted(yes.items(), reverse=True)
    )
    book = Book(
        market_ticker=ticker, seq=second, yes_bids=levels, no_bids=(), received_ts=at(second)
    )
    return BookSnapshot(book, origin)


def delta(second: int, price: str, change: str, side: Side = Side.YES) -> BookDelta:
    return BookDelta("T", at(second), second, side, Price(price), Decimal(change))


def test_changes_are_applied_in_order() -> None:
    states = list(
        replay_book(
            [snapshot(1, {"0.40": "5"}), snapshot(4, {"0.41": "2.5"}, TIMER)],
            [delta(0, "0.10", "9"), delta(2, "0.41", "2.50"), delta(3, "0.40", "-5")],
        )
    )
    assert [{str(lv.price): str(lv.count) for lv in s.book.yes_bids} for s in states] == [
        {"0.4000": "5.00"},
        {"0.4100": "2.50", "0.4000": "5.00"},
        {"0.4100": "2.50"},
        {"0.4100": "2.50"},
    ]
    assert [s.known_until for s in states] == [at(2), at(3), at(4), at(4)]


def test_the_time_before_an_exchange_snapshot_is_unknown() -> None:
    states = list(
        replay_book(
            [snapshot(1, {"0.40": "5"}), snapshot(60, {"0.30": "1"})], [delta(2, "0.40", "1")]
        )
    )
    assert [(s.book.received_ts, s.known_until) for s in states] == [
        (at(1), at(2)),
        (at(2), at(2)),  # nothing is known from 2 until 60
        (at(60), at(60)),
    ]


def test_a_missing_change_is_detected() -> None:
    with pytest.raises(BookHistoryError, match="don't lead to the snapshot"):
        list(replay_book([snapshot(1, {"0.40": "5"}), snapshot(3, {"0.40": "6"}, TIMER)], []))
    with pytest.raises(BookHistoryError, match="would hold -1"):
        list(replay_book([snapshot(1, {"0.40": "5"})], [delta(2, "0.40", "-6")]))


def test_markets_must_be_replayed_one_at_a_time() -> None:
    with pytest.raises(BookHistoryError, match="one market"):
        list(replay_book([snapshot(1, {}), snapshot(2, {}, ticker="OTHER")], []))


def test_nothing_recorded_gives_no_books() -> None:
    assert list(replay_book([], [delta(1, "0.40", "1")])) == []


@given(
    changes=st.lists(
        st.tuples(st.sampled_from(["0.40", "0.41", "0.42"]), st.integers(-300, 300)), max_size=40
    ),
    timer_every=st.integers(2, 7),
)
def test_replay_rebuilds_every_book(changes: list[tuple[str, int]], timer_every: int) -> None:
    truth: dict[str, Decimal] = {}
    expected: list[dict[Price, Decimal]] = [{}]
    snapshots, deltas = [snapshot(0, {})], []
    second = 0
    for price, hundredths in changes:
        change = max(Decimal(hundredths) / 100, -truth.get(price, Decimal(0)))
        if change == 0:
            continue
        second += 1
        truth[price] = truth.get(price, Decimal(0)) + change
        deltas.append(delta(second, price, str(change)))
        now = {p: c for p, c in truth.items() if c}
        expected.append({Price(p): c for p, c in now.items()})
        if second % timer_every == 0:
            second += 1
            snapshots.append(snapshot(second, {p: str(c) for p, c in now.items()}, TIMER))
            expected.append(expected[-1])
    states = list(replay_book(snapshots, deltas))
    assert [{lv.price: lv.count.value for lv in s.book.yes_bids} for s in states] == expected
