"""The order state machine."""

import uuid

import pytest

from common.enums import OrderStatus
from common.money import Count
from execution.orders import client_order_id_for, next_status

S, R, C, X, J = (
    OrderStatus.SUBMITTED,
    OrderStatus.RESTING,
    OrderStatus.CANCELED,
    OrderStatus.EXECUTED,
    OrderStatus.REJECTED,
)


@pytest.mark.parametrize(
    ("current", "reported", "filled", "venue_filled", "expected"),
    [
        (S, R, 0, 0, R),
        (S, J, 0, 0, J),
        (S, C, 0, 0, C),
        (S, X, 5, 5, X),
        (R, C, 2, 2, C),
        # Final only once every fill is here.
        (R, X, 3, 5, R),
        (R, C, 1, 2, R),
        # Late news never reopens a finished order, but can complete it.
        (C, R, 0, 0, C),
        (X, C, 5, 5, X),
        (C, R, 5, 5, X),
        # An order we gave up on turns out to exist.
        (J, R, 0, 0, R),
        (J, C, 0, 0, C),
    ],
)
def test_transitions(
    current: OrderStatus,
    reported: OrderStatus,
    filled: int,
    venue_filled: int,
    expected: OrderStatus,
) -> None:
    assert (
        next_status(
            current,
            reported,
            count=Count(5),
            filled=Count(filled),
            venue_filled=Count(venue_filled),
        )
        is expected
    )


def test_an_intent_always_gets_the_same_order_id() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    assert client_order_id_for(a) == client_order_id_for(a) != client_order_id_for(b)
