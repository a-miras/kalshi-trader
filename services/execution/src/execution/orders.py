"""Orders, what a venue reports about them, and the order state machine. No I/O.

::

    submitted -> resting -> executed
        |           |-----> canceled
        |-> rejected, canceled, executed

The last three are final, with one exception. An order we gave up on
(``unconfirmed``) can still turn out to exist, and a canceled one can still get a
fill that was on its way. What the exchange says then wins.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Protocol
from uuid import UUID, uuid5

from common.enums import Action, OrderStatus, Side
from common.fees import Fees
from common.money import Count, Money, Price

__all__ = [
    "UNCONFIRMED",
    "WORKING",
    "NewFill",
    "Order",
    "OutcomeUnknown",
    "Report",
    "Venue",
    "client_order_id_for",
    "next_status",
]

WORKING = (OrderStatus.SUBMITTED, OrderStatus.RESTING)
UNCONFIRMED = "unconfirmed"
"""Start of the reason on an order the exchange never confirmed."""

_NAMESPACE = UUID("5a0f4f0e-9b0e-4a53-8f39-3c1f6a1f2d16")


def client_order_id_for(intent_id: UUID) -> UUID:
    """The order id for an intent. Always the same one, so a repeated approval can
    neither get a second database row nor a second id on Kalshi."""
    return uuid5(_NAMESPACE, str(intent_id))


@dataclass(frozen=True, slots=True)
class Order:
    """One of our orders, as saved."""

    client_order_id: UUID
    intent_id: UUID
    market_ticker: str
    side: Side
    action: Action
    limit_price: Price
    count: Count
    filled: Count
    post_only: bool
    status: OrderStatus
    exchange_order_id: str | None
    created_at: datetime
    correlation_id: UUID
    fees: Fees | None = None
    """The market's fees; None if they can't be worked out."""

    @property
    def remaining(self) -> Decimal:
        return (self.count - self.filled).value


@dataclass(frozen=True, slots=True)
class NewFill:
    """One execution. ``price`` is for the order's own side."""

    fill_id: str
    price: Price
    count: Count
    fee: Money
    is_taker: bool
    ts: datetime


@dataclass(frozen=True, slots=True)
class Report:
    """What a venue knows about an order now. Safe to apply twice."""

    client_order_id: UUID
    status: OrderStatus
    exchange_order_id: str | None = None
    fills: tuple[NewFill, ...] = field(default=())
    filled: Decimal | None = None
    """The venue's own filled total, when it can be ahead of ``fills``."""
    reason: str | None = None
    ts: datetime | None = None
    group_tripped: bool = False
    """Refused because Kalshi's order group limit was hit."""


class OutcomeUnknown(Exception):
    """The order may or may not exist. Look it up; never send it again."""


class Venue(Protocol):
    """Where orders go: Kalshi, or the paper simulator."""

    async def place(self, order: Order) -> Report:
        """Send a new order. Raises :class:`OutcomeUnknown` without a clear answer."""
        ...

    async def sync(self, order: Order) -> Report | None:
        """The order's current state, or None if the venue doesn't know it (yet)."""
        ...

    async def cancel(self, order: Order, reason: str) -> Report | None:
        """Cancel what is left. None if the venue doesn't know the order (yet)."""
        ...

    async def cancel_everything(self) -> int:
        """Cancel every resting order on the account, ours or not. Returns how many."""
        ...

    async def resting_ids(self) -> list[UUID]:
        """Client order ids of all resting orders on the exchange."""
        ...

    def held(self) -> list[UUID]:
        """Orders the venue keeps in this process's memory (the paper simulator only)."""
        ...

    async def trading_resumed(self) -> None:
        """Someone turned trading back on."""
        ...


def next_status(
    current: OrderStatus, reported: OrderStatus, *, count: Count, filled: Count, venue_filled: Count
) -> OrderStatus:
    """The order's new status, given what the venue says and the fills we have.

    An order only becomes final once all its fills are here, so that a final row
    never has a fill missing.
    """
    if filled == count:
        return OrderStatus.EXECUTED
    if current in (OrderStatus.EXECUTED, OrderStatus.CANCELED):
        return current
    if reported is OrderStatus.SUBMITTED:
        return OrderStatus.RESTING if filled.is_positive() else current
    if reported is OrderStatus.EXECUTED or (
        reported is OrderStatus.CANCELED and venue_filled > filled
    ):
        return OrderStatus.RESTING
    if reported is OrderStatus.REJECTED and filled.is_positive():
        return OrderStatus.CANCELED
    return reported
