"""Exact money, price and probability types.

Floats cannot represent most decimal fractions exactly (``0.1 + 0.2 != 0.3``),
so money never touches a float in this codebase. These types wrap
:class:`decimal.Decimal` at a fixed precision of 4 decimal places, which matches
Kalshi's fixed-point dollar strings (for example ``"0.5600"``).

* :class:`Money`: a signed dollar amount (balances, costs, fees, P&L).
* :class:`Price`: the price of one contract, from $0 to $1.
* :class:`Probability`: a model's probability of YES, from 0 to 1.
* :class:`Count`: a number of contracts, exact to 2 decimal places (Kalshi
  allows fractional contracts such as ``3.50``; ADR 0004).

Construction is exact: an input with more than 4 decimal places is rejected,
never silently rounded. Rounding happens only through the explicit methods
(``round_up_to_cent``, ``Money.ceil_to_cent`` and so on). On the wire (JSON),
all three serialize as strings so no precision is lost.

See docs/adr/0001-money-and-price-representation.md and
docs/adr/0004-fractional-contract-counts.md.
"""

from __future__ import annotations

import re
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Any, ClassVar, Self

from pydantic import GetCoreSchemaHandler, GetJsonSchemaHandler
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import core_schema

__all__ = ["COUNT_DECIMAL_PLACES", "DECIMAL_PLACES", "Count", "Money", "Price", "Probability"]

DECIMAL_PLACES = 4
_QUANTUM = Decimal(1).scaleb(-DECIMAL_PLACES)  # Decimal("0.0001")
COUNT_DECIMAL_PLACES = 2
_COUNT_QUANTUM = Decimal(1).scaleb(-COUNT_DECIMAL_PLACES)  # Decimal("0.01")
_CENT = Decimal("0.01")
_ONE = Decimal(1)
_ZERO = Decimal(0)
_SIGNED_PATTERN = r"^-?\d+(\.\d{1,4})?$"
_UNSIGNED_PATTERN = r"^\d+(\.\d{1,4})?$"
_COUNT_PATTERN = r"^-?\d+(\.\d{1,2})?$"

DecimalInput = Decimal | int | str


def _to_decimal(value: object, type_name: str) -> Decimal:
    """Convert an allowed input to Decimal without any rounding. Floats are refused."""
    if isinstance(value, bool | float):
        raise TypeError(
            f"{type_name} does not accept {type(value).__name__}; "
            "pass a Decimal, int or decimal string such as '0.56'"
        )
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        try:
            result = Decimal(value.strip())
        except InvalidOperation:
            raise ValueError(f"invalid {type_name} string: {value!r}") from None
    else:
        raise TypeError(f"{type_name} does not accept {type(value).__name__}")
    if not result.is_finite():
        raise ValueError(f"{type_name} must be finite, got {value!r}")
    return result


def _exact(value: Decimal, type_name: str, quantum: Decimal = _QUANTUM) -> Decimal:
    """Quantize to ``quantum``, refusing inputs that would need rounding."""
    quantized = value.quantize(quantum)
    if quantized != value:
        places = -quantum.as_tuple().exponent  # type: ignore[operator]
        raise ValueError(
            f"{type_name} {value} has more than {places} decimal places; round it explicitly first"
        )
    # Normalize negative zero so that equal values have identical string forms.
    return quantized if quantized != 0 else _ZERO.quantize(quantum)


class _FixedPoint:
    """Shared behaviour: exact construction, ordering, hashing, string and Pydantic I/O."""

    __slots__ = ("_value",)

    _bounded: ClassVar[bool] = False  # True means the value must be in [0, 1].
    _quantum: ClassVar[Decimal] = _QUANTUM
    _pattern: ClassVar[str | None] = None  # JSON Schema pattern; None picks the default
    _description: ClassVar[str] = ""

    _value: Decimal

    def __init__(self, value: DecimalInput) -> None:
        name = type(self).__name__
        exact = _exact(_to_decimal(value, name), name, self._quantum)
        if self._bounded and not (_ZERO <= exact <= _ONE):
            raise ValueError(f"{name} must be between 0 and 1, got {exact}")
        object.__setattr__(self, "_value", exact)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"{type(self).__name__} is immutable")

    @classmethod
    def parse(cls, text: str) -> Self:
        """Parse a decimal string such as Kalshi's ``"0.5600"``. Same as the constructor."""
        if not isinstance(text, str):
            raise TypeError(f"{cls.__name__}.parse expects str, got {type(text).__name__}")
        return cls(text)

    def to_kalshi(self) -> str:
        """Fixed-point string with every decimal place, e.g. ``"0.5600"`` or ``"3.50"``."""
        return format(self._value, "f")

    # --- comparisons (only against the same type) ---

    def _check(self, other: object) -> Decimal | None:
        if type(other) is type(self):
            return other._value
        return None

    def __eq__(self, other: object) -> bool:
        value = self._check(other)
        if value is None:
            return NotImplemented
        return self._value == value

    def __hash__(self) -> int:
        return hash((type(self).__name__, self._value))

    def __lt__(self, other: Self) -> bool:
        value = self._check(other)
        if value is None:
            return NotImplemented
        return self._value < value

    def __le__(self, other: Self) -> bool:
        value = self._check(other)
        if value is None:
            return NotImplemented
        return self._value <= value

    def __gt__(self, other: Self) -> bool:
        value = self._check(other)
        if value is None:
            return NotImplemented
        return self._value > value

    def __ge__(self, other: Self) -> bool:
        value = self._check(other)
        if value is None:
            return NotImplemented
        return self._value >= value

    def __repr__(self) -> str:
        return f"{type(self).__name__}('{self.to_kalshi()}')"

    @classmethod
    def _example(cls) -> str:
        return "0.5600"

    def __str__(self) -> str:
        return self.to_kalshi()

    def __reduce__(self) -> tuple[type[Self], tuple[str]]:
        return (type(self), (self.to_kalshi(),))

    # --- Pydantic integration: validate from str/int/Decimal, serialize to str in JSON ---

    @classmethod
    def _validate(cls, value: object) -> Self:
        if isinstance(value, cls):
            return value
        try:
            return cls(value)  # type: ignore[arg-type]
        except TypeError as exc:
            # Pydantic reports ValueError as a validation error; TypeError would escape.
            raise ValueError(str(exc)) from None

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: type[Any], handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        return core_schema.no_info_plain_validator_function(
            cls._validate,
            serialization=core_schema.plain_serializer_function_ser_schema(
                lambda v: v.to_kalshi(), when_used="json"
            ),
        )

    @classmethod
    def __get_pydantic_json_schema__(
        cls, schema: core_schema.CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        return {
            "type": "string",
            "pattern": cls._pattern or (_UNSIGNED_PATTERN if cls._bounded else _SIGNED_PATTERN),
            "description": cls._description,
            "examples": [cls._example()],
        }


class Money(_FixedPoint):
    """A signed dollar amount with exactly 4 decimal places.

    Supports ``+`` and ``-`` with other ``Money``, ``*`` by an ``int`` or :class:`Count`,
    negation, and comparisons. Use the explicit rounding helpers to get from
    an unrounded ``Decimal`` (such as a fee formula result) to ``Money``.
    """

    __slots__ = ()
    _description = "Dollar amount as a fixed-point decimal string with up to 4 places"

    @property
    def amount(self) -> Decimal:
        """The exact dollar amount."""
        return self._value

    @classmethod
    def zero(cls) -> Money:
        """$0.0000."""
        return cls(0)

    @classmethod
    def from_cents(cls, cents: int) -> Money:
        """Build from an integer number of cents (``150`` → ``$1.5000``)."""
        if isinstance(cents, bool) or not isinstance(cents, int):
            raise TypeError(f"cents must be int, got {type(cents).__name__}")
        return cls(Decimal(cents) * _CENT)

    @classmethod
    def quantize(cls, value: Decimal, rounding: str = ROUND_HALF_EVEN) -> Money:
        """Round an arbitrary-precision Decimal to 4 places with the given rounding mode."""
        exact = _to_decimal(value, cls.__name__)
        return cls(exact.quantize(_QUANTUM, rounding=rounding))

    @classmethod
    def ceil_to_cent(cls, value: Decimal) -> Money:
        """Round a Decimal up to the next whole cent (Kalshi rounds fees this way)."""
        exact = _to_decimal(value, cls.__name__)
        return cls(exact.quantize(_CENT, rounding=ROUND_CEILING))

    @classmethod
    def floor_to_cent(cls, value: Decimal) -> Money:
        """Round a Decimal down to the whole cent at or below it."""
        exact = _to_decimal(value, cls.__name__)
        return cls(exact.quantize(_CENT, rounding=ROUND_FLOOR))

    def round_up_to_cent(self) -> Money:
        """This amount rounded up (toward +infinity) to a whole cent."""
        return Money.ceil_to_cent(self._value)

    def round_down_to_cent(self) -> Money:
        """This amount rounded down (toward -infinity) to a whole cent."""
        return Money.floor_to_cent(self._value)

    def to_cents(self) -> int:
        """Exact integer cents. Raises if the amount has a fraction of a cent."""
        cents = self._value / _CENT
        if cents != cents.to_integral_value():
            raise ValueError(f"{self!r} is not a whole number of cents; round it first")
        return int(cents)

    def is_zero(self) -> bool:
        return self._value == 0

    def is_negative(self) -> bool:
        return self._value < 0

    def __add__(self, other: Money) -> Money:
        if not isinstance(other, Money):
            return NotImplemented
        return Money(self._value + other._value)

    def __sub__(self, other: Money) -> Money:
        if not isinstance(other, Money):
            return NotImplemented
        return Money(self._value - other._value)

    def __mul__(self, count: int | Count) -> Money:
        """Amount times a contract count. Raises if the exact result needs more than
        4 decimal places (possible with fractional counts); use :meth:`quantize` then."""
        if isinstance(count, Count):
            return Money(self._value * count.value)
        if isinstance(count, bool) or not isinstance(count, int):
            return NotImplemented
        return Money(self._value * count)

    __rmul__ = __mul__

    def __neg__(self) -> Money:
        return Money(-self._value)

    def __abs__(self) -> Money:
        return Money(abs(self._value))


class Price(_FixedPoint):
    """Price of one contract in dollars, from $0 to $1.

    A contract pays $1 if it resolves in its favour, so a price is also the
    market's implied probability: 37 cents means 37%.
    """

    __slots__ = ()
    _bounded = True
    _description = "Contract price in dollars between 0 and 1, fixed-point string"

    @property
    def dollars(self) -> Decimal:
        """The exact price in dollars."""
        return self._value

    @classmethod
    def from_cents(cls, cents: int) -> Price:
        """Build from whole cents (``37`` → ``$0.3700``)."""
        if isinstance(cents, bool) or not isinstance(cents, int):
            raise TypeError(f"cents must be int, got {type(cents).__name__}")
        return cls(Decimal(cents) * _CENT)

    def complement(self) -> Price:
        """The opposite side's price: $1 minus this price.

        Kalshi's book shows bids only, so the best YES ask is the complement of
        the best NO bid, and vice versa.
        """
        return Price(_ONE - self._value)

    def cost(self, count: int | Count) -> Money:
        """Total cost of ``count`` contracts at this price, before fees.

        Exact. With a fractional count and a sub-penny price the exact cost can
        need more than 4 decimal places; that raises instead of rounding.
        """
        if isinstance(count, Count):
            amount = count.value
        elif isinstance(count, bool) or not isinstance(count, int):
            raise TypeError(f"count must be int or Count, got {type(count).__name__}")
        else:
            amount = Decimal(count)
        if amount < 0:
            raise ValueError(f"count must be non-negative, got {count}")
        return Money(self._value * amount)

    def as_money(self) -> Money:
        """This price as a per-contract dollar amount."""
        return Money(self._value)

    def implied_probability(self) -> Probability:
        """The market-implied probability of this side."""
        return Probability(self._value)


class Probability(_FixedPoint):
    """A probability between 0 and 1, kept exact to 4 decimal places.

    Model internals may use floats; convert at the boundary with
    :meth:`from_float`, which rounds explicitly.
    """

    __slots__ = ()
    _bounded = True
    _description = "Probability between 0 and 1 as a fixed-point string"

    @property
    def value(self) -> Decimal:
        """The exact probability."""
        return self._value

    @classmethod
    def from_float(cls, value: float) -> Probability:
        """Round a model's float output to 4 places (half-even).

        This is the only place a float is accepted. It is for probabilities
        only, never money.
        """
        if isinstance(value, bool) or not isinstance(value, float | int):
            raise TypeError(f"expected float, got {type(value).__name__}")
        text = repr(float(value))
        if not re.fullmatch(r"-?\d+(\.\d+)?(e-?\d+)?", text):
            raise ValueError(f"probability must be finite, got {value!r}")
        return cls(Decimal(text).quantize(_QUANTUM, rounding=ROUND_HALF_EVEN))

    def complement(self) -> Probability:
        """Probability of the opposite outcome: 1 minus this."""
        return Probability(_ONE - self._value)


class Count(_FixedPoint):
    """A number of contracts, exact to 2 decimal places (``Count("3.50")``).

    Kalshi allows fractional contracts and sends counts as fixed-point strings
    such as ``"10.00"``; :meth:`to_kalshi` produces that format. A Count is
    signed so it can also hold a net position (positive YES, negative NO) or a
    book delta; event fields restrict the sign where it matters
    (``PositiveCount``, ``NonNegativeCount`` in :mod:`common.events`).

    Supports ``+`` and ``-`` with other Counts, negation, ``abs`` and
    comparisons. Cost is ``price.cost(count)``. See ADR 0004.
    """

    __slots__ = ()
    _quantum = _COUNT_QUANTUM
    _pattern = _COUNT_PATTERN
    _description = "Contract count as a fixed-point decimal string with up to 2 places"

    @classmethod
    def _example(cls) -> str:
        return "10.00"

    @property
    def value(self) -> Decimal:
        """The exact count."""
        return self._value

    @classmethod
    def zero(cls) -> Count:
        """0.00 contracts."""
        return cls(0)

    def is_zero(self) -> bool:
        return self._value == 0

    def is_negative(self) -> bool:
        return self._value < 0

    def is_positive(self) -> bool:
        return self._value > 0

    def is_whole(self) -> bool:
        """True for a whole number of contracts, such as ``3.00``."""
        return self._value == self._value.to_integral_value()

    def floor(self) -> int:
        """The whole number of contracts at or below this count."""
        return int(self._value.to_integral_value(rounding=ROUND_FLOOR))

    def __add__(self, other: Count) -> Count:
        if not isinstance(other, Count):
            return NotImplemented
        return Count(self._value + other._value)

    def __sub__(self, other: Count) -> Count:
        if not isinstance(other, Count):
            return NotImplemented
        return Count(self._value - other._value)

    def __neg__(self) -> Count:
        return Count(-self._value)

    def __abs__(self) -> Count:
        return Count(abs(self._value))
