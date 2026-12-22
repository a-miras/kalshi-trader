"""Kalshi's fee model (fee schedule effective July 7, 2026).

* taker fee = 0.07 * M * C * P * (1 - P)
* maker fee = 0.0175 * M * C * P * (1 - P), only for series that charge makers

``C`` is the number of contracts, ``P`` the price and ``M`` the multiplier. An
order's cash total is rounded to a whole cent in Kalshi's favour, and the
difference is part of the fee. At whole-cent prices that is the README's
"round up" formula. Kalshi carries the rounding across an order's fills, so
several small fills cost about the same as one.

The risk engine has its own fee estimate on purpose: it doubles as a check on
this one.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from common.enums import Action
from common.money import Money, Price

__all__ = ["Fees", "UnknownFeeError"]

TAKER_RATE = Decimal("0.07")
MAKER_RATE = Decimal("0.0175")
_ONE = Decimal(1)
_ZERO = Decimal(0)

_MAKER_SHARE = {
    "quadratic": _ZERO,
    "quadratic_with_maker_fees": _ONE,
    "quadratic_with_combo_maker_fees": Decimal(2),
}
"""Kalshi's ``fee_type``, and how many times the maker rate it charges."""


class UnknownFeeError(ValueError):
    """The fee structure isn't one this model covers, so the market can't be priced."""


@dataclass(frozen=True, slots=True)
class Fees:
    """Fee rates for one market, with the multipliers already applied."""

    taker: Decimal = TAKER_RATE
    maker: Decimal = _ZERO

    @classmethod
    def from_kalshi(
        cls,
        series: Mapping[str, Any],
        event: Mapping[str, Any] | None = None,
        maker_multiplier: Decimal = _ZERO,
    ) -> Fees:
        """Rates from Kalshi's raw series and event objects.

        An event can override its series. ``maker_multiplier`` is the ``series``
        table's own column; the higher maker rate wins.
        """
        event = event or {}
        fee_type = event.get("fee_type_override") or series.get("fee_type")
        multiplier = event.get("fee_multiplier_override")
        if multiplier is None:
            multiplier = series.get("fee_multiplier")
        share = _MAKER_SHARE.get(fee_type) if isinstance(fee_type, str) else None
        if share is None:
            raise UnknownFeeError(f"fee type {fee_type!r} is not supported")
        m = _multiplier(multiplier)
        return cls(taker=TAKER_RATE * m, maker=MAKER_RATE * max(share * m, maker_multiplier))

    def order_fee(self, price: Price, count: int, action: Action, *, maker: bool) -> Money:
        """The fee for a whole order of ``count`` contracts filled at ``price``."""
        rate = self.maker if maker else self.taker
        cash = price.dollars * count
        raw = rate * cash * (_ONE - price.dollars)
        if action is Action.BUY:
            return Money.quantize(Money.ceil_to_cent(cash + raw).amount - cash)
        return Money.quantize(cash - Money.floor_to_cent(cash - raw).amount)


def _multiplier(value: Any) -> Decimal:
    """``fee_multiplier`` arrives as a JSON number. Missing means 1."""
    if value is None:
        return _ONE
    try:
        parsed = Decimal(str(value))
    except InvalidOperation:
        raise UnknownFeeError(f"fee multiplier {value!r} is not a number") from None
    if not parsed.is_finite() or parsed < _ZERO:
        raise UnknownFeeError(f"fee multiplier {value!r} is not valid")
    return parsed
