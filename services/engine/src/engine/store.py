"""Postgres access for the engine."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from common.db.models import (
    MarketRow,
    ModelStatus,
    ModelVersionRow,
    PredictionRow,
    RawSignalRow,
)
from common.domain import Market, Strike
from common.enums import MarketStatus, Mode, Source, StrikeType
from common.events import Envelope, Prediction, RawSignal, new_envelope

__all__ = ["EngineStore", "ModelChangedError"]


class ModelChangedError(Exception):
    """A registered version has other parameters than the ones in the code."""


class EngineStore:
    def __init__(self, engine: AsyncEngine, mode: Mode) -> None:
        self._engine = engine
        self.mode = mode

    @classmethod
    def from_url(cls, url: str, mode: Mode) -> EngineStore:
        return cls(create_async_engine(url, pool_pre_ping=True), mode)

    async def aclose(self) -> None:
        await self._engine.dispose()

    async def register(self, model: str, version: str, params: dict[str, Any]) -> ModelStatus:
        """Record the version as live the first time it runs. Later its status is left
        alone, so a version someone retired stays retired."""
        t = ModelVersionRow
        async with self._engine.begin() as conn:
            await conn.execute(
                insert(t)
                .values(model=model, version=version, status=ModelStatus.LIVE, params=params)
                .on_conflict_do_nothing()
            )
            row = (
                await conn.execute(
                    select(t.status, t.params).where(t.model == model, t.version == version)
                )
            ).one()
        if row.params != params:
            raise ModelChangedError(
                f"{model} {version} is already recorded with other parameters; "
                "give the new ones a new version"
            )
        return ModelStatus(row.status)

    async def markets(self, series: Collection[str], now: datetime) -> list[Market]:
        """Every market of the events that still have one open."""
        t = MarketRow
        events = select(t.event_ticker).where(
            t.series_ticker.in_(series), t.status == MarketStatus.OPEN, t.close_time > now
        )
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                select(
                    t.ticker,
                    t.event_ticker,
                    t.series_ticker,
                    t.title,
                    t.category,
                    t.status,
                    t.open_time,
                    t.close_time,
                    t.raw,
                )
                .where(t.event_ticker.in_(events))
                .order_by(t.event_ticker, t.ticker)
            )
            found = []
            for row in rows:
                values = dict(row._mapping)
                found.append(Market(strike=_strike(values.pop("raw")), **values))
        return found

    async def signals(self, provider: str, since: datetime) -> list[RawSignal]:
        t = RawSignalRow
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                select(
                    t.signal_id,
                    t.provider,
                    t.name,
                    t.subject,
                    t.fetched_at,
                    t.valid_from,
                    t.valid_to,
                    t.values.label("content"),
                ).where(t.provider == provider, t.fetched_at >= since)
            )
            found = []
            for row in rows:
                values = dict(row._mapping)
                found.append(RawSignal(values=values.pop("content"), **values))
        return found

    async def current(self, model: str, version: str, now: datetime) -> list[Envelope[Prediction]]:
        """This version's predictions that haven't expired, oldest first."""
        t = PredictionRow
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                select(
                    t.prediction_id,
                    t.market_ticker,
                    t.model,
                    t.model_version,
                    t.probability,
                    t.as_of,
                    t.expires_at,
                    t.correlation_id,
                )
                .where(
                    t.mode == self.mode,
                    t.model == model,
                    t.model_version == version,
                    t.expires_at > now,
                )
                .order_by(t.as_of, t.market_ticker)
            )
            found = []
            for row in rows:
                values = dict(row._mapping)
                correlation_id = values.pop("correlation_id")
                found.append(self.envelope(Prediction(**values), correlation_id, now))
        return found

    def envelope(self, p: Prediction, correlation_id: UUID, now: datetime) -> Envelope[Prediction]:
        return new_envelope(
            p, source=Source.ENGINE, mode=self.mode, correlation_id=correlation_id, ts=now
        )

    async def save(self, envelopes: Sequence[Envelope[Prediction]]) -> None:
        rows = [
            {
                **{k: getattr(e.payload, k) for k in type(e.payload).model_fields},
                "mode": self.mode,
                "correlation_id": e.correlation_id,
            }
            for e in envelopes
        ]
        async with self._engine.begin() as conn:
            await conn.execute(insert(PredictionRow).values(rows))


def _strike(raw: dict[str, Any]) -> Strike | None:
    """The strike in Kalshi's market record, or None if it isn't one we understand."""
    try:
        return Strike(
            type=StrikeType(str(raw.get("strike_type"))),
            floor=_decimal(raw.get("floor_strike")),
            cap=_decimal(raw.get("cap_strike")),
        )
    except (ValueError, InvalidOperation):
        return None


def _decimal(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))
