"""Runs strategies: decides when they may act, and saves what they decide.

A strategy only compares numbers. The runner checks everything around it:
trading is on, the market is open, the prediction and the order book are fresh,
and nothing is already in progress in that market. It has no Redis: it returns
the events to publish, already saved.

**Skips are saved once** per prediction and reason. A book can change many times
a second, and each change would otherwise repeat the same skip.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from common.enums import DecisionOutcome, Mode, Source
from common.events import (
    Book,
    Decision,
    Envelope,
    Intent,
    Payload,
    Prediction,
    new_envelope,
)
from common.logs import correlation_context, get_logger
from common.protocols import Strategy
from strategy.fees import Fees
from strategy.metrics import Metrics
from strategy.store import MarketState, Snapshot, StrategyStore

__all__ = ["StrategyRunner"]

log = get_logger(__name__)

CLOCK_TOLERANCE = timedelta(seconds=1)
"""How far in the future a book may be dated before its time counts as wrong."""

Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(slots=True)
class _Watch:
    """One market with a live prediction."""

    prediction: Envelope[Prediction]
    told: bool = False
    """Whether the strategies have seen this prediction."""
    skips: set[tuple[str, str]] = field(default_factory=set)
    """(strategy, reason code) already saved for this prediction."""


class StrategyRunner:
    """Not safe for concurrent calls: await one method at a time."""

    def __init__(
        self,
        *,
        strategies: Callable[[dict[str, Fees]], Sequence[Strategy]],
        store: StrategyStore,
        max_book_age: timedelta,
        max_state_age: timedelta = timedelta(seconds=10),
        metrics: Metrics | None = None,
        clock: Clock = _utc_now,
    ) -> None:
        """``strategies`` builds the strategies around the fee table the runner updates."""
        self._fees: dict[str, Fees] = {}
        self._strategies = tuple(strategies(self._fees))
        self._store = store
        self._max_book_age = max_book_age
        self._max_state_age = max_state_age
        self.metrics = metrics or Metrics()
        self.clock = clock
        self._watched: dict[str, _Watch] = {}
        self._books: dict[str, Book] = {}
        self._state: Snapshot | None = None

    @property
    def mode(self) -> Mode:
        return self._store.mode

    # ----------------------------------------------------------------- inputs

    async def load(self) -> None:
        """Pick up the predictions made before a restart."""
        for envelope in await self._store.latest_predictions(self.clock()):
            self._watch(envelope)

    async def refresh(self) -> None:
        """Reload positions, orders and market status."""
        now = self.clock()
        state = await self._store.snapshot(tuple(self._watched), now)
        self._state = state
        self._fees.clear()
        self._fees.update({t: m.fees for t, m in state.markets.items() if m.fees is not None})
        self.metrics.markets.set(sum(m.is_open for m in state.markets.values()))

    def waiting(self) -> list[str]:
        """Markets with a prediction the strategies haven't seen yet."""
        return [t for t, w in self._watched.items() if not w.told]

    async def on_prediction(self, envelope: Envelope[Prediction]) -> None:
        """Take in a new prediction. It is :meth:`waiting` until acted on."""
        p = envelope.payload
        if p.expires_at <= self.clock():
            self.metrics.predictions.labels("expired").inc()
            return
        if not await self._store.accept(envelope):
            self.metrics.predictions.labels("not_live").inc()
            log.info("prediction not traded on", market=p.market_ticker, model=p.model)
            return
        self.metrics.predictions.labels("accepted").inc()
        self._watch(envelope)

    async def on_book(self, book: Book) -> list[Envelope[Any]]:
        """Look at a market again because its order book changed."""
        last = self._books.get(book.market_ticker)
        if last is not None and book.received_ts < last.received_ts:
            return []
        self._books[book.market_ticker] = book
        return await self.consider(book.market_ticker)

    def _watch(self, envelope: Envelope[Prediction]) -> None:
        p = envelope.payload
        known = self._watched.get(p.market_ticker)
        if known is not None:
            seen = known.prediction.payload
            if seen.prediction_id == p.prediction_id or seen.as_of > p.as_of:
                return
        self._watched[p.market_ticker] = _Watch(envelope)

    # ----------------------------------------------------------------- deciding

    async def consider(self, ticker: str) -> list[Envelope[Any]]:
        """Let the strategies look at one market, if they may act there now."""
        watch = self._watched.get(ticker)
        if watch is None:
            return []
        started = time.monotonic()
        with correlation_context(watch.prediction.correlation_id):
            try:
                return await self._decide(ticker, watch)
            finally:
                self.metrics.latency.observe(time.monotonic() - started)

    async def _decide(self, ticker: str, watch: _Watch) -> list[Envelope[Any]]:
        now = self.clock()
        p = watch.prediction.payload
        if p.expires_at <= now:
            events = await self._skip(watch, "prediction_expired: waiting for a new one", now)
            del self._watched[ticker]
            return events
        state = self._state
        if state is None or now - state.taken_at > self._max_state_age:
            return []  # what we hold and have on order isn't known
        market = state.markets.get(ticker)
        if market is None:
            return []  # the next refresh loads it
        if not state.trading_enabled:
            return await self._skip(watch, "trading_off: the kill switch is on", now)
        if not market.is_open:
            return await self._skip(watch, "market_closed: the market is not open", now)
        if market.busy:
            return []
        book = self._books.get(ticker)
        if book is None or not self._fresh(book, now):
            return await self._skip(watch, "book_stale: no recent order book", now)

        events = []
        first, watch.told = not watch.told, True
        for strategy in self._strategies:
            if first:
                found = strategy.on_prediction(p, book, market.position)
            else:
                found = strategy.on_book(book, market.position)
            events += await self._keep(strategy.name, found, watch, market, state, now)
        return events

    def _fresh(self, book: Book, now: datetime) -> bool:
        return -CLOCK_TOLERANCE <= book.age(now) < self._max_book_age

    # ----------------------------------------------------------------- saving

    async def _keep(
        self,
        name: str,
        found: list[Intent | Decision],
        watch: _Watch,
        market: MarketState,
        state: Snapshot,
        now: datetime,
    ) -> list[Envelope[Any]]:
        """Save a strategy's output. Returns the events for what was saved."""
        intents = {i.intent_id: i for i in found if isinstance(i, Intent)}
        decisions = [d for d in found if isinstance(d, Decision)]
        if {d.intent_id for d in decisions if d.intent_id} != set(intents):
            raise ValueError(f"{name}: every intent needs exactly one trade decision")
        events: list[Envelope[Any]] = []
        for decision in decisions:
            if decision.outcome is DecisionOutcome.SKIP or decision.intent_id is None:
                events += await self._save_skip(watch, decision, now)
                continue
            intent = intents[decision.intent_id]
            refused = (intent.prediction_id, intent.action) in state.rejected
            if market.busy or refused:
                continue
            # Blocked from here on, whatever happens to the save. A refresh decides next.
            market.busy = True
            correlation_id = watch.prediction.correlation_id
            if not await self._store.save_trade(decision, intent, now, correlation_id):
                continue
            self._count(decision)
            log.info(
                "trade requested",
                strategy=name,
                market=intent.market_ticker,
                intent_id=str(intent.intent_id),
                reason=intent.reason,
            )
            events += [self._event(decision, now, watch), self._event(intent, now, watch)]
        return events

    async def _skip(self, watch: _Watch, reason: str, now: datetime) -> list[Envelope[Any]]:
        """The runner's own skip, recorded for every strategy."""
        p = watch.prediction.payload
        events: list[Envelope[Any]] = []
        for strategy in self._strategies:
            decision = Decision(
                decision_id=uuid4(),
                strategy=strategy.name,
                market_ticker=p.market_ticker,
                outcome=DecisionOutcome.SKIP,
                reason=reason,
                prediction_id=p.prediction_id,
                model_probability=p.probability,
            )
            events += await self._save_skip(watch, decision, now)
        return events

    async def _save_skip(
        self, watch: _Watch, decision: Decision, now: datetime
    ) -> list[Envelope[Any]]:
        key = (decision.strategy, _code(decision.reason))
        if key in watch.skips:
            return []
        await self._store.save_skip(decision, now, watch.prediction.correlation_id)
        watch.skips.add(key)
        self._count(decision)
        return [self._event(decision, now, watch)]

    def _count(self, decision: Decision) -> None:
        self.metrics.decisions.labels(
            decision.strategy, decision.outcome.value, _code(decision.reason)
        ).inc()

    def _event(self, payload: Payload, now: datetime, watch: _Watch) -> Envelope[Any]:
        correlation_id: UUID = watch.prediction.correlation_id
        return new_envelope(
            payload, source=Source.STRATEGY, mode=self.mode, correlation_id=correlation_id, ts=now
        )


def _code(reason: str) -> str:
    """Reasons start with a short code: ``edge_too_small: buying YES at ...``."""
    return reason.split(":", 1)[0]
