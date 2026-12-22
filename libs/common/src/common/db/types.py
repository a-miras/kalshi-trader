"""SQLAlchemy column types that store the WP0.2 value types exactly.

* ``MoneyType``: ``NUMERIC(14, 4)`` ⇄ :class:`common.money.Money`
* ``PriceType`` / ``ProbabilityType``: ``NUMERIC(5, 4)`` ⇄ ``Price`` / ``Probability``
* ``CountType``: ``NUMERIC(12, 2)`` ⇄ :class:`common.money.Count` (ADR 0004)
* ``CountChangeType``: signed ``NUMERIC(12, 2)`` ⇄ ``Decimal`` (ADR 0009)
* ``UtcDateTime``: ``timestamptz``; rejects naive datetimes, returns UTC
* ``str_enum``: a WP0.2 ``StrEnum`` stored as text with a CHECK constraint

See docs/adr/0001-money-and-price-representation.md, 0002-database-schema.md and
0004-fractional-contract-counts.md.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import DateTime, Dialect, Enum, Numeric
from sqlalchemy.types import TypeDecorator

from common.money import Count, Money, Price, Probability

__all__ = [
    "COUNT_PRECISION",
    "MONEY_PRECISION",
    "CountChangeType",
    "CountType",
    "MoneyType",
    "PriceType",
    "ProbabilityType",
    "UtcDateTime",
    "str_enum",
]

MONEY_PRECISION = 14  # up to $9,999,999,999.9999
COUNT_PRECISION = 12  # up to 9,999,999,999.99 contracts


class MoneyType(TypeDecorator[Money]):
    """``NUMERIC(14, 4)`` holding :class:`Money`. Floats are rejected on write."""

    impl = Numeric(MONEY_PRECISION, 4, asdecimal=True)
    cache_ok = True

    def process_bind_param(self, value: Money | None, dialect: Dialect) -> Decimal | None:
        if value is None:
            return None
        if not isinstance(value, Money):
            raise TypeError(f"expected Money, got {type(value).__name__}")
        return value.amount

    def process_result_value(self, value: Any, dialect: Dialect) -> Money | None:
        return None if value is None else Money(value)


class PriceType(TypeDecorator[Price]):
    """``NUMERIC(5, 4)`` holding :class:`Price` (0 to 1 dollars)."""

    impl = Numeric(5, 4, asdecimal=True)
    cache_ok = True

    def process_bind_param(self, value: Price | None, dialect: Dialect) -> Decimal | None:
        if value is None:
            return None
        if not isinstance(value, Price):
            raise TypeError(f"expected Price, got {type(value).__name__}")
        return value.dollars

    def process_result_value(self, value: Any, dialect: Dialect) -> Price | None:
        return None if value is None else Price(value)


class ProbabilityType(TypeDecorator[Probability]):
    """``NUMERIC(5, 4)`` holding :class:`Probability` (0 to 1)."""

    impl = Numeric(5, 4, asdecimal=True)
    cache_ok = True

    def process_bind_param(self, value: Probability | None, dialect: Dialect) -> Decimal | None:
        if value is None:
            return None
        if not isinstance(value, Probability):
            raise TypeError(f"expected Probability, got {type(value).__name__}")
        return value.value

    def process_result_value(self, value: Any, dialect: Dialect) -> Probability | None:
        return None if value is None else Probability(value)


class CountType(TypeDecorator[Count]):
    """``NUMERIC(12, 2)`` holding a contract :class:`Count` (fractional contracts allowed)."""

    impl = Numeric(COUNT_PRECISION, 2, asdecimal=True)
    cache_ok = True

    def process_bind_param(self, value: Count | None, dialect: Dialect) -> Decimal | None:
        if value is None:
            return None
        if not isinstance(value, Count):
            raise TypeError(f"expected Count, got {type(value).__name__}")
        return value.value

    def process_result_value(self, value: Any, dialect: Dialect) -> Count | None:
        return None if value is None else Count(value)


class CountChangeType(TypeDecorator[Decimal]):
    """``NUMERIC(12, 2)`` holding a signed change in contracts. Never rounds."""

    impl = Numeric(COUNT_PRECISION, 2, asdecimal=True)
    cache_ok = True

    def process_bind_param(self, value: Decimal | None, dialect: Dialect) -> Decimal | None:
        if value is None:
            return None
        if not isinstance(value, Decimal):
            raise TypeError(f"expected Decimal, got {type(value).__name__}")
        if not value.is_finite() or value != round(value, 2):
            raise ValueError(f"contract change {value} has more than 2 decimal places")
        return value

    def process_result_value(self, value: Any, dialect: Dialect) -> Decimal | None:
        return None if value is None else Decimal(value)


class UtcDateTime(TypeDecorator[datetime]):
    """``timestamptz``. Naive datetimes are rejected; values come back in UTC."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("naive datetime; pass a timezone-aware (UTC) datetime")
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return None if value is None else value.astimezone(UTC)


def str_enum(enum_cls: type[StrEnum], name: str) -> Enum:
    """Store a ``StrEnum`` by value as VARCHAR with a named CHECK constraint.

    Text plus CHECK (not a native Postgres ENUM) keeps later migrations simple:
    adding a value is a constraint change, not an ``ALTER TYPE``.
    """
    return Enum(
        enum_cls,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=max(len(m.value) for m in enum_cls),
        values_callable=lambda cls: [m.value for m in cls],
        validate_strings=True,
    )
