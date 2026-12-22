"""Domain types used by the plugin protocols that are not themselves events."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Protocol, Self

from pydantic import BaseModel, ConfigDict, model_validator

from common.enums import MarketStatus, StrikeType
from common.events import RawSignal, Ticker, UtcDatetime

__all__ = ["Market", "SignalView", "Strike"]


class Strike(BaseModel):
    """The values that make a market resolve YES, for example a high from 62 to 63.

    ``greater`` means strictly above ``floor`` and ``less`` strictly below ``cap``, as in
    Kalshi's rules. ``between`` includes both ends.
    """

    model_config = ConfigDict(
        frozen=True, extra="forbid", strict=True, use_attribute_docstrings=True
    )

    type: StrikeType
    floor: Decimal | None = None
    """Set for ``greater`` and ``between``."""
    cap: Decimal | None = None
    """Set for ``less`` and ``between``."""

    @model_validator(mode="after")
    def _ends_match_type(self) -> Self:
        if (self.floor is not None) != (self.type is not StrikeType.LESS):
            raise ValueError(f"{self.type} strike with floor {self.floor}")
        if (self.cap is not None) != (self.type is not StrikeType.GREATER):
            raise ValueError(f"{self.type} strike with cap {self.cap}")
        if self.floor is not None and self.cap is not None and self.floor > self.cap:
            raise ValueError(f"floor {self.floor} is above cap {self.cap}")
        return self


class Market(BaseModel):
    """One yes/no contract and where it sits in Kalshi's series → event → market hierarchy."""

    model_config = ConfigDict(
        frozen=True, extra="forbid", strict=True, use_attribute_docstrings=True
    )

    ticker: Ticker
    event_ticker: Ticker
    series_ticker: Ticker
    title: str
    category: str | None = None
    status: MarketStatus
    open_time: UtcDatetime | None = None
    close_time: UtcDatetime
    """When trading stops."""
    strike: Strike | None = None
    """What makes it resolve YES, if it is about a number (ADR 0011)."""


class SignalView(Protocol):
    """Read-only access to raw signals as they were known at ``as_of``.

    Implementations must never return a signal fetched after ``as_of``. That
    guarantee is what keeps backtests free of look-ahead.
    """

    @property
    def as_of(self) -> datetime:
        """The point in time this view represents."""
        ...

    def latest(self, provider: str, name: str, subject: str) -> RawSignal | None:
        """The most recently fetched matching signal, or None."""
        ...

    def history(
        self, provider: str, name: str, subject: str, since: datetime
    ) -> Sequence[RawSignal]:
        """Matching signals fetched in ``[since, as_of]``, oldest first."""
        ...
