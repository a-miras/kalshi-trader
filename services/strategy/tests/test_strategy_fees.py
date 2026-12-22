"""The fee model: Kalshi's formulas, rounding and fee types."""

from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from common.enums import Action
from common.money import Money, Price
from strategy.fees import Fees, UnknownFeeError

BUY, SELL = Action.BUY, Action.SELL
STANDARD = Fees.from_kalshi({"fee_type": "quadratic", "fee_multiplier": 1})
WITH_MAKER = Fees.from_kalshi({"fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1})


@pytest.mark.parametrize(
    ("price", "count", "fee"),
    [
        ("0.50", 100, "1.75"),  # 0.07 * 100 * 0.25
        ("0.50", 1, "0.02"),  # 0.0175 rounds up
        ("0.45", 10, "0.18"),  # 0.17325 rounds up
        ("0.01", 1, "0.01"),
        ("0.99", 100, "0.07"),  # 0.0693 rounds up
    ],
)
def test_taker_fee_by_hand(price: str, count: int, fee: str) -> None:
    for action in Action:
        assert STANDARD.order_fee(Price(price), count, action, maker=False) == Money(fee)


def test_maker_fee_is_free_unless_the_series_charges_it() -> None:
    assert STANDARD.order_fee(Price("0.50"), 100, BUY, maker=True) == Money(0)
    # 0.0175 * 100 * 0.25 = 0.4375
    assert WITH_MAKER.order_fee(Price("0.50"), 100, BUY, maker=True) == Money("0.44")


def test_sub_cent_prices_round_the_cash_total() -> None:
    # Kalshi's documented example: 1 contract at 5.5c with a small fee costs 6c in all.
    assert STANDARD.order_fee(Price("0.055"), 1, BUY, maker=False) == Money("0.005")
    # Selling: 5.5c less a 0.36c fee pays out 5c.
    assert STANDARD.order_fee(Price("0.055"), 1, SELL, maker=False) == Money("0.005")


def test_multipliers_and_overrides() -> None:
    double = Fees.from_kalshi({"fee_type": "quadratic", "fee_multiplier": 2})
    assert double.taker == Decimal("0.14") and double.maker == 0
    combo = Fees.from_kalshi({"fee_type": "quadratic_with_combo_maker_fees"})
    assert combo.maker == Decimal("0.035")
    series = {"fee_type": "quadratic", "fee_multiplier": 1}
    event = {"fee_type_override": "quadratic_with_maker_fees", "fee_multiplier_override": 0.5}
    assert Fees.from_kalshi(series, event) == Fees(Decimal("0.035"), Decimal("0.00875"))
    unset = {"fee_type_override": None, "fee_multiplier_override": None}
    assert Fees.from_kalshi(series, unset) == STANDARD
    # Our own column can only raise the maker rate.
    assert Fees.from_kalshi(series, None, Decimal(1)).maker == Decimal("0.0175")


@pytest.mark.parametrize(
    "series",
    [
        {},
        {"fee_type": "flat"},
        {"fee_type": "something_new"},
        {"fee_type": "quadratic", "fee_multiplier": "x"},
        {"fee_type": "quadratic", "fee_multiplier": -1},
        {"fee_type": "quadratic", "fee_multiplier": "NaN"},
    ],
)
def test_unknown_fees_are_refused(series: dict[str, object]) -> None:
    with pytest.raises(UnknownFeeError):
        Fees.from_kalshi(series)


@given(ticks=st.integers(1, 999), count=st.integers(1, 5000), action=st.sampled_from(list(Action)))
def test_the_fee_is_the_formula_plus_less_than_a_cent(
    ticks: int, count: int, action: Action
) -> None:
    price = Price(Decimal(ticks) / 1000)
    raw = Decimal("0.07") * count * price.dollars * (1 - price.dollars)
    fee = STANDARD.order_fee(price, count, action, maker=False).amount
    assert raw <= fee < raw + Decimal("0.01")
    cash = price.dollars * count + (fee if action is BUY else -fee)
    assert cash == cash.quantize(Decimal("0.01"))
