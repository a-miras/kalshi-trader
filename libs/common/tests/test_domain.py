"""Strikes: which values make a market resolve YES."""

from decimal import Decimal

import pytest
from pydantic import ValidationError

from common.domain import Strike
from common.enums import StrikeType


def test_each_type_takes_its_own_ends() -> None:
    Strike(type=StrikeType.GREATER, floor=Decimal(65))
    Strike(type=StrikeType.LESS, cap=Decimal(58))
    Strike(type=StrikeType.BETWEEN, floor=Decimal(62), cap=Decimal(63))


@pytest.mark.parametrize(
    ("kind", "floor", "cap"),
    [
        (StrikeType.GREATER, None, None),
        (StrikeType.GREATER, 65, 70),
        (StrikeType.LESS, 58, None),
        (StrikeType.BETWEEN, 62, None),
        (StrikeType.BETWEEN, 63, 62),
    ],
)
def test_impossible_strikes_are_refused(
    kind: StrikeType, floor: int | None, cap: int | None
) -> None:
    with pytest.raises(ValidationError):
        Strike(
            type=kind,
            floor=None if floor is None else Decimal(floor),
            cap=None if cap is None else Decimal(cap),
        )
