"""Plugin interfaces (README, "Plugin interfaces").

A plugin is any class with the right attributes and methods; no inheritance is
needed. mypy checks conformance wherever a plugin is used as one of these types.

Strategies and models are pure: no I/O and no clock reads. Time comes in as
``now``, and data comes in as arguments. That is what lets the same code run in
backtest, paper and live.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from common.domain import Market, SignalView
from common.events import Book, Decision, Intent, Position, Prediction, RawSignal

__all__ = ["Model", "SignalProvider", "Strategy"]


@runtime_checkable
class SignalProvider(Protocol):
    """Fetches outside data on a schedule. The only plugin type allowed to do I/O."""

    name: str
    schedule: str
    """Cron expression, e.g. ``"*/15 * * * *"``."""

    async def fetch(self, now: datetime) -> list[RawSignal]: ...


@runtime_checkable
class Model(Protocol):
    """Turns signals into a calibrated probability for one market."""

    name: str
    version: str

    def predict(self, market: Market, signals: SignalView, now: datetime) -> Prediction | None: ...


@runtime_checkable
class Strategy(Protocol):
    """Compares predictions with prices after fees and decides what to trade."""

    name: str

    def on_prediction(
        self, p: Prediction, book: Book, pos: Position
    ) -> list[Intent | Decision]: ...

    def on_book(self, book: Book, pos: Position) -> list[Intent | Decision]: ...
