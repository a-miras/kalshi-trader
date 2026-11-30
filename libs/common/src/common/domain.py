"""Domain types used by the plugin protocols that are not themselves events."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Protocol

from pydantic import BaseModel, ConfigDict

from common.enums import MarketStatus
from common.events import RawSignal, Ticker, UtcDatetime

__all__ = ["Market", "SignalView"]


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
