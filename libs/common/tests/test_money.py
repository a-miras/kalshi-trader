"""Money math: exact arithmetic, explicit rounding, bounds and conversions."""

import pickle
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel

from common.money import Money, Price, Probability

# Exact 4-place decimals across a realistic range of dollar amounts.
amounts = st.decimals(
    min_value=Decimal("-1000000"),
    max_value=Decimal("1000000"),
    places=4,
    allow_nan=False,
    allow_infinity=False,
)
unit_interval = st.decimals(
    min_value=Decimal(0), max_value=Decimal(1), places=4, allow_nan=False, allow_infinity=False
)
counts = st.integers(min_value=0, max_value=100_000)


# --------------------------------------------------------------------- construction


class TestMoneyConstruction:
    def test_accepts_decimal_int_and_string(self) -> None:
        assert Money(Decimal("1.25")) == Money("1.25") == Money("1.2500")
        assert Money(3) == Money("3.0000")

    @pytest.mark.parametrize("bad", [0.1, 1.0, True])
    def test_rejects_float_and_bool(self, bad: object) -> None:
        with pytest.raises(TypeError):
            Money(bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", ["1.00001", "0.12345", Decimal("0.00001")])
    def test_rejects_more_than_four_places_instead_of_rounding(self, bad: object) -> None:
        with pytest.raises(ValueError, match="decimal places"):
            Money(bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", ["NaN", "Infinity", "-inf", "abc", ""])
    def test_rejects_non_finite_and_garbage(self, bad: str) -> None:
        with pytest.raises(ValueError):
            Money(bad)

    def test_is_immutable(self) -> None:
        m = Money("1")
        with pytest.raises(AttributeError):
            m._value = Decimal(2)

    def test_negative_zero_is_normalized(self) -> None:
        assert Money("-0.0000").to_kalshi() == "0.0000"
        assert Money("-0") == Money.zero()


# --------------------------------------------------------------------- arithmetic


class TestMoneyArithmetic:
    def test_decimal_fractions_are_exact(self) -> None:
        # The classic float failure: 0.1 + 0.2 != 0.3.
        assert Money("0.1") + Money("0.2") == Money("0.3")

    def test_add_sub_neg_abs(self) -> None:
        assert Money("10.50") - Money("0.75") == Money("9.75")
        assert -Money("2.5") == Money("-2.5")
        assert abs(Money("-2.5")) == Money("2.5")

    def test_multiply_by_int_count(self) -> None:
        assert Money("0.37") * 10 == Money("3.70")
        assert 3 * Money("0.0001") == Money("0.0003")

    def test_cannot_multiply_by_float_or_money(self) -> None:
        with pytest.raises(TypeError):
            Money("1") * 1.5  # type: ignore[operator]
        with pytest.raises(TypeError):
            Money("1") * Money("2")  # type: ignore[operator]

    def test_cannot_mix_types(self) -> None:
        with pytest.raises(TypeError):
            Money("1") + Decimal(1)  # type: ignore[operator]
        with pytest.raises(TypeError):
            Money("0.5") + Price("0.5")  # type: ignore[operator]
        assert Money("0.5") != Price("0.5")
        assert Money("1") != Decimal(1)

    def test_ordering(self) -> None:
        assert Money("1.99") < Money("2") <= Money("2.0000") < Money("2.0001")
        assert max(Money("3"), Money("-4"), Money("2")) == Money("3")

    def test_hash_matches_equality(self) -> None:
        assert len({Money("1"), Money("1.0"), Money("1.0000")}) == 1

    @given(amounts, amounts)
    def test_add_then_subtract_is_identity(self, a: Decimal, b: Decimal) -> None:
        assert Money(a) + Money(b) - Money(b) == Money(a)

    @given(amounts, amounts)
    def test_addition_commutes(self, a: Decimal, b: Decimal) -> None:
        assert Money(a) + Money(b) == Money(b) + Money(a)

    @given(amounts, counts)
    def test_multiplication_is_repeated_addition(self, a: Decimal, n: int) -> None:
        total = Money.zero()
        for _ in range(min(n, 50)):
            total = total + Money(a)
        assert total == Money(a) * min(n, 50)


# --------------------------------------------------------------------- rounding and conversion


class TestMoneyRounding:
    @pytest.mark.parametrize(
        ("value", "up", "down"),
        [
            ("0.0001", "0.01", "0.00"),
            ("0.0175", "0.02", "0.01"),
            ("1.00", "1.00", "1.00"),
            ("-0.0050", "0.00", "-0.01"),
            ("2.9901", "3.00", "2.99"),
        ],
    )
    def test_round_to_cent(self, value: str, up: str, down: str) -> None:
        assert Money(value).round_up_to_cent() == Money(up)
        assert Money(value).round_down_to_cent() == Money(down)

    def test_ceil_to_cent_from_unrounded_decimal(self) -> None:
        # A fee formula result such as 0.07 * 3 * 0.37 * 0.63 = 0.048951 rounds up to 5 cents.
        raw = Decimal("0.07") * 3 * Decimal("0.37") * Decimal("0.63")
        assert Money.ceil_to_cent(raw) == Money("0.05")
        assert Money.floor_to_cent(raw) == Money("0.04")

    def test_quantize_rounds_half_even_by_default(self) -> None:
        assert Money.quantize(Decimal("0.00005")) == Money("0.0000")
        assert Money.quantize(Decimal("0.00015")) == Money("0.0002")

    def test_quantize_rejects_float(self) -> None:
        with pytest.raises(TypeError):
            Money.quantize(0.1)  # type: ignore[arg-type]

    @given(amounts)
    def test_round_up_is_at_least_value_and_within_a_cent(self, a: Decimal) -> None:
        m = Money(a)
        up = m.round_up_to_cent()
        assert m <= up < m + Money("0.01")
        assert up.to_cents() * Decimal("0.01") == up.amount

    @given(amounts)
    def test_round_down_is_at_most_value_and_within_a_cent(self, a: Decimal) -> None:
        m = Money(a)
        down = m.round_down_to_cent()
        assert m - Money("0.01") < down <= m


class TestMoneyConversion:
    def test_cents_round_trip(self) -> None:
        assert Money.from_cents(150) == Money("1.50")
        assert Money("1.50").to_cents() == 150
        assert Money.from_cents(-7).to_cents() == -7

    def test_to_cents_refuses_fractional_cents(self) -> None:
        with pytest.raises(ValueError, match="whole number of cents"):
            Money("0.005").to_cents()

    def test_from_cents_rejects_non_int(self) -> None:
        with pytest.raises(TypeError):
            Money.from_cents(1.5)  # type: ignore[arg-type]

    def test_kalshi_string_format(self) -> None:
        assert Money.parse("0.5600").to_kalshi() == "0.5600"
        assert Money("12").to_kalshi() == "12.0000"
        assert str(Money("-3.1")) == "-3.1000"
        assert repr(Money("0.56")) == "Money('0.5600')"

    @given(amounts)
    def test_string_round_trip_is_exact(self, a: Decimal) -> None:
        m = Money(a)
        assert Money.parse(m.to_kalshi()) == m

    def test_pickle_round_trip(self) -> None:
        assert pickle.loads(pickle.dumps(Money("1.2345"))) == Money("1.2345")


# --------------------------------------------------------------------- Price


class TestPrice:
    def test_bounds(self) -> None:
        assert Price("0") == Price(0)
        assert Price("1") == Price(1)
        for bad in ("-0.01", "1.0001", "2"):
            with pytest.raises(ValueError, match="between 0 and 1"):
                Price(bad)

    def test_complement_gives_other_side(self) -> None:
        # Best NO bid of 55 cents means the best YES ask is 45 cents.
        assert Price("0.55").complement() == Price("0.45")

    def test_cost_of_contracts(self) -> None:
        assert Price("0.37").cost(10) == Money("3.70")
        assert Price("0.0150").cost(3) == Money("0.0450")
        assert Price("0.5").cost(0) == Money.zero()
        with pytest.raises(ValueError):
            Price("0.5").cost(-1)
        with pytest.raises(TypeError):
            Price("0.5").cost(1.0)  # type: ignore[arg-type]

    def test_from_cents_and_conversions(self) -> None:
        assert Price.from_cents(37) == Price("0.37")
        assert Price("0.37").as_money() == Money("0.37")
        assert Price("0.37").implied_probability() == Probability("0.37")

    @given(unit_interval)
    def test_price_plus_complement_is_one_dollar(self, p: Decimal) -> None:
        price = Price(p)
        assert price.as_money() + price.complement().as_money() == Money("1")
        assert price.complement().complement() == price

    @given(unit_interval, counts)
    def test_cost_is_exact_product(self, p: Decimal, n: int) -> None:
        assert Price(p).cost(n).amount == p * n


# --------------------------------------------------------------------- Probability


class TestProbability:
    def test_bounds(self) -> None:
        with pytest.raises(ValueError):
            Probability("1.5")
        with pytest.raises(ValueError):
            Probability("-0.1")

    def test_from_float_rounds_explicitly(self) -> None:
        assert Probability.from_float(0.123456) == Probability("0.1235")
        assert Probability.from_float(1.0) == Probability("1")
        assert Probability.from_float(1e-9) == Probability("0")

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), 1.2, -0.01])
    def test_from_float_rejects_invalid(self, bad: float) -> None:
        with pytest.raises(ValueError):
            Probability.from_float(bad)

    def test_constructor_still_rejects_float(self) -> None:
        with pytest.raises(TypeError):
            Probability(0.5)  # type: ignore[arg-type]

    @given(unit_interval)
    def test_complement_sums_to_one(self, p: Decimal) -> None:
        assert Probability(p).value + Probability(p).complement().value == 1


# --------------------------------------------------------------------- Pydantic


class _Order(BaseModel):
    price: Price
    cost: Money
    p: Probability


class TestPydanticIntegration:
    def test_json_uses_strings(self) -> None:
        order = _Order(price=Price("0.56"), cost=Money("5.6"), p=Probability("0.6"))
        assert order.model_dump_json() == '{"price":"0.5600","cost":"5.6000","p":"0.6000"}'

    def test_json_round_trip(self) -> None:
        order = _Order(price=Price("0.56"), cost=Money("-5.6"), p=Probability("0.6"))
        assert _Order.model_validate_json(order.model_dump_json()) == order

    def test_validation_rejects_json_floats(self) -> None:
        with pytest.raises(ValueError):
            _Order.model_validate_json('{"price": 0.56, "cost": "1", "p": "0.5"}')

    def test_json_schema_is_string_with_pattern(self) -> None:
        schema = _Order.model_json_schema()["properties"]
        assert schema["cost"]["type"] == "string"
        assert schema["cost"]["pattern"] == r"^-?\d+(\.\d{1,4})?$"
        assert schema["price"]["pattern"] == r"^\d+(\.\d{1,4})?$"
