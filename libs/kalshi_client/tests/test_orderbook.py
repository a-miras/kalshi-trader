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
