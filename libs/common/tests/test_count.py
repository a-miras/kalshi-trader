"""Contract counts: exact fractional contracts (ADR 0004)."""

import pickle
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel, ValidationError

from common.events import NonNegativeCount, PositiveCount, PositiveWholeCount
from common.money import Count, Money, Price

counts = st.decimals(
    min_value=Decimal("-100000"),
    max_value=Decimal("100000"),
    places=2,
    allow_nan=False,
    allow_infinity=False,
)
non_negative_counts = st.decimals(
    min_value=Decimal(0), max_value=Decimal("100000"), places=2, allow_nan=False
)
whole_cent_prices = st.integers(min_value=0, max_value=100).map(Price.from_cents)


class TestConstruction:
    def test_accepts_decimal_int_and_string(self) -> None:
        assert Count(Decimal("3.5")) == Count("3.50") == Count("3.5")
        assert Count(10) == Count("10.00")

    @pytest.mark.parametrize("bad", [0.5, 1.0, True])
    def test_rejects_float_and_bool(self, bad: object) -> None:
        with pytest.raises(TypeError):
            Count(bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", ["1.001", "0.125", Decimal("0.001")])
    def test_rejects_more_than_two_places(self, bad: str | Decimal) -> None:
        with pytest.raises(ValueError, match="more than 2 decimal places"):
            Count(bad)

    def test_kalshi_format_has_two_places(self) -> None:
        assert Count("3.5").to_kalshi() == "3.50"
        assert Count(10).to_kalshi() == "10.00"
        assert str(Count("-2")) == "-2.00"
        assert repr(Count("0.5")) == "Count('0.50')"

    def test_negative_zero_is_normalized(self) -> None:
        assert Count("-0.00").to_kalshi() == "0.00"

    def test_not_equal_to_other_types(self) -> None:
        # Strict like Money: compare Counts with Counts, never with bare numbers.
        assert Count(1) != 1
        assert Count(1) != Money(1)

    def test_pickles(self) -> None:
        assert pickle.loads(pickle.dumps(Count("3.25"))) == Count("3.25")


class TestArithmetic:
    @given(counts, counts)
    def test_add_and_subtract_are_exact(self, a: Decimal, b: Decimal) -> None:
        assert (Count(a) + Count(b)).value == a + b
        assert (Count(a) - Count(b)).value == a - b

    def test_negation_and_abs(self) -> None:
        assert -Count("1.5") == Count("-1.5")
        assert abs(Count("-1.5")) == Count("1.5")

    def test_sign_and_whole_helpers(self) -> None:
        assert Count(0).is_zero() and Count.zero().is_zero()
        assert Count("0.01").is_positive() and not Count("0.01").is_whole()
        assert Count("-0.01").is_negative()
        assert Count("3.00").is_whole()
        assert Count("3.99").floor() == 3
        assert Count("-0.5").floor() == -1

    @given(whole_cent_prices, non_negative_counts)
    def test_cost_of_fractional_count_at_whole_cent_price_is_exact(
        self, price: Price, count: Decimal
    ) -> None:
        assert price.cost(Count(count)).amount == price.dollars * count
        assert price.as_money() * Count(count) == price.cost(Count(count))

    def test_cost_that_needs_rounding_raises(self) -> None:
        # A sub-penny price times a fractional count can need 6 places: never rounded silently.
        with pytest.raises(ValueError, match="more than 4 decimal places"):
            Price("0.0015").cost(Count("0.33"))

    def test_cost_rejects_negative_count(self) -> None:
        with pytest.raises(ValueError, match="non-negative"):
            Price("0.5").cost(Count(-1))

    def test_cost_still_accepts_int(self) -> None:
        assert Price("0.42").cost(10) == Money("4.20")


class _Counts(BaseModel):
    model_config = {"strict": True}

    any_count: Count
    positive: PositiveCount
    non_negative: NonNegativeCount
    whole: PositiveWholeCount


class TestPydantic:
    def test_json_round_trip_uses_strings(self) -> None:
        model = _Counts(
            any_count=Count("-1.5"),
            positive=Count("0.5"),
            non_negative=Count(0),
            whole=Count(3),
        )
        data = model.model_dump_json()
        assert '"positive":"0.50"' in data and '"whole":"3.00"' in data
        assert _Counts.model_validate_json(data) == model

    def test_validates_from_kalshi_strings(self) -> None:
        model = _Counts.model_validate(
            {"any_count": "-2", "positive": "10.00", "non_negative": "0.00", "whole": "1"}
        )
        assert model.positive == Count(10)

    @pytest.mark.parametrize(
        ("field", "value", "message"),
        [
            ("positive", "0", "greater than 0"),
            ("non_negative", "-0.01", "must not be negative"),
            ("whole", "2.5", "whole contracts"),
            ("whole", "0", "greater than 0"),
            ("positive", 1.5, "does not accept float"),
        ],
    )
    def test_rejects_bad_counts(self, field: str, value: object, message: str) -> None:
        data: dict[str, object] = {
            "any_count": "1",
            "positive": "1",
            "non_negative": "1",
            "whole": "1",
        }
        data[field] = value
        with pytest.raises(ValidationError, match=message):
            _Counts.model_validate(data)
