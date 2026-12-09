"""Where signals go: a :class:`SignalStore` protocol, a Postgres implementation
(``raw_signals``) and an in-memory one for tests."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from common.db.models import RawSignalRow
from common.events import RawSignal

__all__ = ["CONTENT_HASH", "InMemorySignalStore", "PostgresSignalStore", "SignalStore", "StoredKey"]

CONTENT_HASH = "content_hash"
"""Key in ``values`` holding a hash of the rest of ``values`` (see :mod:`signals.service`)."""


@dataclass(frozen=True, slots=True)
class StoredKey:
    """Enough about a stored signal to tell whether a new fetch is a repeat."""

    provider: str
    name: str
    subject: str
    fetched_at: datetime
    valid_from: datetime
    content_hash: str | None


class SignalStore(Protocol):
    async def save(self, signals: Sequence[RawSignal]) -> None:
        """Insert signals. Saving the same ``signal_id`` twice is a no-op."""
        ...

    async def recent(self, provider: str, since: datetime) -> list[StoredKey]:
        """Keys of ``provider``'s signals fetched at or after ``since``, oldest first."""
        ...


def _row(signal: RawSignal) -> dict[str, Any]:
    return {
        "signal_id": signal.signal_id,
        "fetched_at": signal.fetched_at,
        "provider": signal.provider,
        "name": signal.name,
        "subject": signal.subject,
        "valid_from": signal.valid_from,
        "valid_to": signal.valid_to,
        "values": signal.model_dump(mode="json")["values"],
    }


class PostgresSignalStore:
    """Writes ``raw_signals`` with SQLAlchemy Core (asyncpg)."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    @classmethod
    def from_url(cls, url: str) -> PostgresSignalStore:
        return cls(create_async_engine(url, pool_pre_ping=True))

    async def aclose(self) -> None:
        await self._engine.dispose()

    async def save(self, signals: Sequence[RawSignal]) -> None:
        if not signals:
            return
        statement = insert(RawSignalRow).values([_row(s) for s in signals]).on_conflict_do_nothing()
        async with self._engine.begin() as conn:
            await conn.execute(statement)

    async def recent(self, provider: str, since: datetime) -> list[StoredKey]:
        t = RawSignalRow
        statement = (
            select(
                t.provider,
                t.name,
                t.subject,
                t.fetched_at,
                t.valid_from,
                t.values[CONTENT_HASH].astext,
            )
            .where(t.provider == provider, t.fetched_at >= since)
            .order_by(t.fetched_at)
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(statement)).all()
        return [StoredKey(*row) for row in rows]


class InMemorySignalStore:
    """For tests: keeps every saved signal in a list."""

    def __init__(self) -> None:
        self.signals: list[RawSignal] = []
        self.fail_next = 0
        """Make the next N saves raise, to test error handling."""

    async def save(self, signals: Sequence[RawSignal]) -> None:
        if self.fail_next:
            self.fail_next -= 1
            raise ConnectionError("store unavailable")
        known = {s.signal_id for s in self.signals}
        self.signals.extend(s for s in signals if s.signal_id not in known)

    async def recent(self, provider: str, since: datetime) -> list[StoredKey]:
        found = [
            StoredKey(
                s.provider,
                s.name,
                s.subject,
                s.fetched_at,
                s.valid_from,
                _str_or_none(s.values.get(CONTENT_HASH)),
            )
            for s in self.signals
            if s.provider == provider and s.fetched_at >= since
        ]
        return sorted(found, key=lambda k: k.fetched_at)

    def by_name(self) -> dict[tuple[str, str], list[RawSignal]]:
        grouped: dict[tuple[str, str], list[RawSignal]] = defaultdict(list)
        for signal in self.signals:
            grouped[(signal.name, signal.subject)].append(signal)
        return dict(grouped)


def _str_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None
