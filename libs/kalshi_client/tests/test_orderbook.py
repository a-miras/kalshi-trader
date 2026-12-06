"""Local order book: snapshot and delta math, including property tests."""

from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from common.enums import Side
from common.money import Price
from kalshi_client.errors import OrderbookInconsistent
from kalshi_client.orderbook import LocalOrderbook


def _book() -> LocalOrderbook:
    book = LocalOrderbook("T")
    book.apply_snapshot(
        [(Price("0.40"), Decimal("25")), (Price("0.42"), Decimal("10"))],
        [(Price("0.55"), Decimal("5"))],
    )
    return book


def test_snapshot_best_prices_and_asks() -> None:
    book = _book()
    assert book.synced
    assert book.best_bid(Side.YES) == Price("0.42")
    assert book.best_ask(Side.YES) == Price("0.45")
    assert book.best_ask(Side.NO) == Price("0.58")
    assert book.bids(Side.YES) == [(Price("0.42"), Decimal("10")), (Price("0.40"), Decimal("25"))]


def test_delta_adds_removes_and_creates_levels() -> None:
    book = _book()
    book.apply_delta(Side.YES, Price("0.42"), Decimal("-10"))
    assert book.best_bid(Side.YES) == Price("0.40")
    book.apply_delta(Side.NO, Price("0.57"), Decimal("1.5"))
    assert book.best_bid(Side.NO) == Price("0.57")
    assert book.best_ask(Side.YES) == Price("0.43")


def test_negative_level_means_out_of_sync() -> None:
    book = _book()
    with pytest.raises(OrderbookInconsistent):
        book.apply_delta(Side.NO, Price("0.55"), Decimal("-6"))
    assert not book.synced


def test_empty_book() -> None:
    book = LocalOrderbook("T")
    book.apply_snapshot([], [])
    assert book.best_bid(Side.YES) is None and book.best_ask(Side.YES) is None


prices = st.integers(min_value=1, max_value=99).map(Price.from_cents)
counts = st.decimals(min_value=Decimal("0.01"), max_value=Decimal(500), places=2)
sides = st.sampled_from([Side.YES, Side.NO])


@given(st.lists(st.tuples(sides, prices, counts, st.booleans()), max_size=60))
def test_book_matches_reference_model(ops: list[tuple[Side, Price, Decimal, bool]]) -> None:
    """Any valid sequence of adds and removals leaves the book equal to a plain model."""
    book = LocalOrderbook("T")
    book.apply_snapshot([], [])
    model: dict[Side, dict[Price, Decimal]] = {Side.YES: {}, Side.NO: {}}
    for side, price, count, remove in ops:
        current = model[side].get(price, Decimal(0))
        delta = -min(count, current) if remove else count
        if delta == 0:
            continue
        book.apply_delta(side, price, delta)
        new = current + delta
        if new == 0:
            model[side].pop(price, None)
        else:
            model[side][price] = new
    for side in (Side.YES, Side.NO):
        expected = sorted(model[side].items(), key=lambda kv: kv[0], reverse=True)
        assert book.bids(side) == expected
        assert all(count > 0 for _, count in book.bids(side))
    yes_best = book.best_bid(Side.YES)
    no_best = book.best_bid(Side.NO)
    assert book.best_ask(Side.NO) == (yes_best.complement() if yes_best else None)
    assert book.best_ask(Side.YES) == (no_best.complement() if no_best else None)


# --------------------------------------------------------------------- exchange clock ordering


def _waiting() -> LocalOrderbook:
    return LocalOrderbook("T")


def test_buffered_deltas_newer_than_the_snapshot_are_replayed() -> None:
    book = _waiting()
    book.buffer_delta(Side.YES, Price("0.40"), Decimal("-25"), clock=11)
    book.buffer_delta(Side.YES, Price("0.42"), Decimal("25"), clock=12)
    book.buffer_delta(Side.YES, Price("0.30"), Decimal("1"), clock=9)  # already in snapshot
    replayed = book.apply_snapshot(
        [(Price("0.40"), Decimal("25")), (Price("0.30"), Decimal("1"))], [], clock=10
    )
    assert replayed == 2
    assert book.bids(Side.YES) == [(Price("0.42"), Decimal("25")), (Price("0.30"), Decimal("1"))]
    assert book.clock == 12


def test_deltas_at_or_below_the_book_clock_are_ignored() -> None:
    book = _waiting()
    book.apply_snapshot([(Price("0.40"), Decimal("25"))], [], clock=10)
    assert not book.apply_delta(Side.YES, Price("0.40"), Decimal("5"), clock=10)
    assert not book.apply_delta(Side.YES, Price("0.40"), Decimal("5"), clock=3)
    assert book.apply_delta(Side.YES, Price("0.40"), Decimal("5"), clock=11)
    assert book.bids(Side.YES) == [(Price("0.40"), Decimal("30"))]


def test_deltas_sharing_a_clock_are_all_applied() -> None:
    """One exchange event (an amended quote) moves 1 contract from 0.40 to 0.41.
    Both deltas carry the event's clock; skipping the second left the live book
    one contract short and later made a level go negative."""
    book = _waiting()
    book.apply_snapshot([(Price("0.40"), Decimal("25"))], [], clock=10)
    assert book.apply_delta(Side.YES, Price("0.40"), Decimal("-1"), clock=11)
    assert book.apply_delta(Side.YES, Price("0.41"), Decimal("1"), clock=11)
    assert book.apply_delta(Side.YES, Price("0.41"), Decimal("-1"), clock=12)
    assert book.bids(Side.YES) == [(Price("0.40"), Decimal("24"))]
    assert book.clock == 12


def test_buffered_deltas_sharing_a_clock_are_all_replayed() -> None:
    book = _waiting()
    book.buffer_delta(Side.NO, Price("0.58"), Decimal("1"), clock=11)
    book.buffer_delta(Side.YES, Price("0.37"), Decimal("1"), clock=11)
    assert book.apply_snapshot([], [], clock=10) == 2
    assert book.bids(Side.NO) == [(Price("0.58"), Decimal("1"))]
    assert book.bids(Side.YES) == [(Price("0.37"), Decimal("1"))]


def test_without_clocks_behaviour_is_unchanged() -> None:
    book = _waiting()
    book.buffer_delta(Side.YES, Price("0.40"), Decimal("5"), clock=None)  # can't order: dropped
    assert book.apply_snapshot([(Price("0.40"), Decimal("25"))], []) == 0
    assert book.apply_delta(Side.YES, Price("0.40"), Decimal("5"))
    assert book.bids(Side.YES) == [(Price("0.40"), Decimal("30"))]


def test_a_snapshot_without_clock_drops_buffered_deltas() -> None:
    book = _waiting()
    book.buffer_delta(Side.YES, Price("0.42"), Decimal("1"), clock=5)
    assert book.apply_snapshot([(Price("0.40"), Decimal("25"))], [], clock=None) == 0
    assert book.bids(Side.YES) == [(Price("0.40"), Decimal("25"))]


def test_marking_unsynced_drops_buffered_deltas() -> None:
    book = _waiting()
    book.buffer_delta(Side.YES, Price("0.42"), Decimal("1"), clock=5)
    book.mark_unsynced()
    assert book.apply_snapshot([], [], clock=1) == 0
    assert book.bids(Side.YES) == []


def test_buffering_is_only_for_a_book_waiting_for_its_snapshot() -> None:
    with pytest.raises(RuntimeError):
        _book().buffer_delta(Side.YES, Price("0.4"), Decimal("1"), clock=1)


def test_too_many_buffered_deltas_is_inconsistent(monkeypatch: pytest.MonkeyPatch) -> None:
    import kalshi_client.orderbook as orderbook

    monkeypatch.setattr(orderbook, "MAX_PENDING_DELTAS", 2)
    book = _waiting()
    book.buffer_delta(Side.YES, Price("0.4"), Decimal("1"), clock=1)
    book.buffer_delta(Side.YES, Price("0.4"), Decimal("1"), clock=2)
    with pytest.raises(OrderbookInconsistent, match="before a snapshot"):
        book.buffer_delta(Side.YES, Price("0.4"), Decimal("1"), clock=3)


@given(st.lists(st.integers(min_value=-3, max_value=3), min_size=1, max_size=30), st.data())
def test_property_snapshot_race_converges(changes: list[int], data: st.DataObject) -> None:
    """However many changes overtake the snapshot, the result equals the true book."""
    truth: dict[Price, Decimal] = {Price("0.50"): Decimal(100)}
    history: list[tuple[Price, Decimal, int]] = []
    for clock, change in enumerate(changes, start=1):
        price = Price("0.50") if change % 2 else Price("0.51")
        new = truth.get(price, Decimal(0)) + Decimal(change)
        if new < 0:
            continue
        truth[price] = new
        history.append((price, Decimal(change), clock))
    cut = data.draw(st.integers(min_value=0, max_value=len(history)))
    # The snapshot is taken after `cut` changes; every delta reaches us before it.
    snap: dict[Price, Decimal] = {Price("0.50"): Decimal(100)}
    for price, amount, _ in history[:cut]:
        snap[price] = snap.get(price, Decimal(0)) + amount
    snap_clock = history[cut - 1][2] if cut else 0
    book = _waiting()
    for price, amount, at in history:
        book.buffer_delta(Side.YES, price, amount, at)
    book.apply_snapshot(list(snap.items()), [], clock=snap_clock)
    expected = {p: c for p, c in truth.items() if c != 0}
    assert dict(book.bids(Side.YES)) == expected
