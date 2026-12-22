"""A :class:`common.domain.SignalView` over signals already in memory."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import datetime

from common.events import RawSignal

__all__ = ["LoadedSignals"]


class LoadedSignals:
    """What was known at ``as_of``. Later signals are dropped, so nobody can peek."""

    def __init__(self, signals: Iterable[RawSignal], as_of: datetime) -> None:
        self._as_of = as_of
        self._found: dict[tuple[str, str, str], list[RawSignal]] = defaultdict(list)
        for signal in sorted(signals, key=lambda s: s.fetched_at):
            if signal.fetched_at <= as_of:
                self._found[signal.provider, signal.name, signal.subject].append(signal)

    @property
    def as_of(self) -> datetime:
        return self._as_of

    def latest(self, provider: str, name: str, subject: str) -> RawSignal | None:
        found = self._found.get((provider, name, subject))
        return found[-1] if found else None

    def history(
        self, provider: str, name: str, subject: str, since: datetime
    ) -> Sequence[RawSignal]:
        found = self._found.get((provider, name, subject), [])
        return [s for s in found if s.fetched_at >= since]
