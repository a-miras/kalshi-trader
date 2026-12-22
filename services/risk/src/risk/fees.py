"""Fee estimates for risk checks, from the README's fee formulas.

* taker fee = round up(0.07 * C * P * (1 - P))
* maker fee = round up(0.0175 * M * C * P * (1 - P))

The risk engine computes fees itself instead of trusting the strategy. Where
Kalshi's data leaves room for doubt it picks the higher fee: a discount
multiplier below 1 is ignored, and a series that charges maker fees (or whose
fee type isn't known) counts as charging them in full.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from common.money import Money, Price

__all__ = ["FeeRates", "UnknownFeeError"]

TAKER_RATE = Decimal("0.07")
MAKER_RATE = Decimal("0.0175")
_ONE = Decimal(1)
_ZERO = Decimal(0)


class UnknownFeeError(ValueError):
    """The series' fee structure isn't one the formulas cover."""


@dataclass(frozen=True, slots=True)
class FeeRates:
    """Fee rates for one series, already multiplied out."""

    taker: Decimal = TAKER_RATE
    maker: Decimal = MAKER_RATE

    @classmethod
    def for_series(cls, maker_multiplier: Decimal, raw: Mapping[str, Any]) -> FeeRates:
        """Rates from a ``series`` row: its maker multiplier and Kalshi's raw fee fields."""
        fee_type = raw.get("fee_type")
        if fee_type == "flat":
            raise UnknownFeeError("flat fee series are not supported")
        multiplier = _multiplier(raw.get("fee_multiplier"))
        no_maker_fee = fee_type == "quadratic"
        maker = maker_multiplier if no_maker_fee else max(maker_multiplier, multiplier)
        return cls(taker=TAKER_RATE * multiplier, maker=MAKER_RATE * maker)

    def rate(self, *, post_only: bool) -> Decimal:
        """Only a post-only order is sure to pay the maker rate."""
        return self.maker if post_only else self.taker

    def per_contract(self, price: Price, *, post_only: bool) -> Decimal:
        """Fee per contract before rounding."""
        return self.rate(post_only=post_only) * price.dollars * (_ONE - price.dollars)

    def total(self, price: Price, count: int, *, post_only: bool) -> Money:
        """Fee for an order of ``count`` contracts, rounded up to a cent."""
        return Money.ceil_to_cent(self.per_contract(price, post_only=post_only) * count)


def _multiplier(value: Any) -> Decimal:
    """Kalshi's ``fee_multiplier``, never below 1. It arrives as a JSON number."""
    if value is None:
        return _ONE
    try:
        parsed = Decimal(str(value))
    except InvalidOperation:
        raise UnknownFeeError("fee_multiplier is not a number") from None
    if not parsed.is_finite() or parsed < _ZERO:
        raise UnknownFeeError("fee_multiplier is not a valid number")
    return max(parsed, _ONE)
