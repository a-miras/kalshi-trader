"""The risk engine service.

* **Intents** (``strat.intents``, consumer group ``risk``): each one is judged
  in a single database transaction, then the answer goes to ``risk.approved`` or
  ``risk.rejected``. An entry is acknowledged only after its answer is on the
  bus. If the engine stops in between, the entry is read again and the saved
  verdict is published, so an intent never gets two different approvals.
* **Order books** (``md.books``): only the time of the newest book per market.
* **Monitor**: checks the loss limits even when nothing trades.
* **Heartbeat**: ``degraded`` while the engine can't approve anything.

**Kill switch.** A daily loss turns trading off until the next UTC day, when the
engine turns it back on, but only if the engine itself was the last to turn it
off. A drawdown stays off until someone resumes trading; drawdown is
then measured from the equity at that moment, or it would trip again at once.
Cancelling resting orders when trading goes off is the execution service's job.

**Failing closed.** Any error or timeout while judging an intent is a rejection.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from common.bus import Publisher, decode_entry
from common.config import RiskLimits
from common.db.models import RiskVerdict
from common.enums import Action, AlertSeverity, Mode, Source, Stream
from common.events import (
    Alert,
    Book,
    Envelope,
    Heartbeat,
    Intent,
    IntentApproved,
    IntentRejected,
    Payload,
    new_envelope,
)
from common.logs import correlation_context, get_logger
from common.money import Count
from risk.config import RiskServiceSettings
from risk.metrics import Metrics
from risk.rules import (
    BUY_CHECKS,
    SELL_CHECKS,
    Bankroll,
    RiskState,
    Verdict,
    bankroll_problem,
    evaluate,
    loss_breach,
)
from risk.store import ACTOR, Baseline, RiskStore, RiskTx, StoredDecision

__all__ = ["GROUP", "RiskEngine", "RiskService"]

log = get_logger(__name__)

GROUP = "risk"
CONSUMER = "risk-1"
"""A fixed name, so a restarted engine finds the entries it hadn't finished."""
BLOCK_MS = 1000
BATCH = 50
RETRY_SECONDS = 1.0
REASON_LENGTH = 200
"""Longest reason an ``intent.rejected`` event can carry."""
DRAWDOWN = "max_drawdown"
MINUTE = timedelta(minutes=1)
BASELINE_STEP = 100
"""After a restart from a drawdown, a new high is saved once it is 1/100 higher."""

Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(slots=True)
class _Guard:
    """Kill switch and bankroll after the loss limits were applied."""

    trading_enabled: bool
    bankroll: Bankroll | None
    problem: str | None
    alerts: list[Alert] = field(default_factory=list)


class RiskEngine:
    """Judges intents and applies the loss limits. No Redis: returns what to publish."""

    def __init__(
        self,
        *,
        store: RiskStore,
        limits: RiskLimits,
        config: RiskServiceSettings,
        mode: Mode,
        metrics: Metrics | None = None,
        clock: Clock = _utc_now,
    ) -> None:
        self._store = store
        self._limits = limits
        self._config = config
        self.mode = mode
        self.metrics = metrics or Metrics()
        self.clock = clock
        self._books: dict[str, datetime] = {}

    def note_book(self, book: Book) -> None:
        """Remember when the newest book for this market arrived."""
        last = self._books.get(book.market_ticker)
        if last is None or book.received_ts > last:
            self._books[book.market_ticker] = book.received_ts

    # ----------------------------------------------------------------- intents

    async def decide(self, envelope: Envelope[Intent]) -> list[Envelope[Any]]:
        """Judge one intent and save the verdict. Returns the events to publish."""
        intent = envelope.payload
        started = time.monotonic()
        with correlation_context(envelope.correlation_id):
            try:
                events = await asyncio.wait_for(
                    self._decide(envelope), self._config.decision_timeout
                )
            except Exception as exc:
                # Nothing was approved: the transaction rolled back or its outcome is
                # unknown, and no approval is published.
                self.metrics.errors.labels("intent").inc()
                log.error(
                    "intent could not be judged", intent_id=str(intent.intent_id), exc_info=True
                )
                reason = f"internal_error: {type(exc).__name__}"
                events = [self._answer(envelope, Verdict(0, reasons=(reason,)), self.clock())]
            finally:
                self.metrics.latency.observe(time.monotonic() - started)
        return events

    async def _decide(self, envelope: Envelope[Intent]) -> list[Envelope[Any]]:
        intent = envelope.payload
        now = self.clock()
        async with self._store.begin(self.mode) as tx:
            stored = await tx.decision(intent.intent_id)
            if stored is not None and stored.verdict is not None:
                return [self._repeat(envelope, stored)]
            guard = await self._guard(tx, now, envelope.correlation_id)
            if stored is None:
                verdict = Verdict(0, reasons=("decision: no decision row for this intent",))
            elif stored.intent != intent:
                verdict = Verdict(0, reasons=("decision: intent differs from the stored one",))
            else:
                state = await self._state(tx, envelope, guard, now)
                verdict = evaluate(intent, state, self._limits)
            if stored is not None:
                await tx.record_verdict(intent.intent_id, verdict, now)
        self._log(intent, verdict)
        answer = self._answer(envelope, verdict, now)
        return [answer, *(self._event(a, now, envelope.correlation_id) for a in guard.alerts)]

    async def _state(
        self, tx: RiskTx, envelope: Envelope[Intent], guard: _Guard, now: datetime
    ) -> RiskState:
        intent = envelope.payload
        market = await tx.market(intent.market_ticker)
        holdings = None
        if market is not None:
            holdings = await tx.holdings(market, intent.side, now - self._config.reservation)
        return RiskState(
            now=now,
            intent_ts=envelope.ts,
            trading_enabled=guard.trading_enabled,
            book_received_ts=self._books.get(intent.market_ticker),
            market=market,
            prediction=await tx.prediction(intent.prediction_id),
            bankroll=guard.bankroll,
            exposure=holdings.exposure if holdings else None,
            committed_count=holdings.committed_count if holdings else None,
            sellable_count=holdings.sellable_count if holdings else None,
            recent_approvals=await tx.recent_approvals(now - MINUTE),
            max_intent_age=self._config.max_intent_age,
            max_bankroll_age=self._config.max_bankroll_age,
        )

    def _repeat(self, envelope: Envelope[Intent], stored: StoredDecision) -> Envelope[Any]:
        """The answer given before, with its original time."""
        log.warning("intent seen again; repeating the saved verdict")
        decided_at = stored.decided_at or self.clock()
        if stored.verdict is RiskVerdict.APPROVED and stored.approved_count:
            checks = BUY_CHECKS if stored.intent.action is Action.BUY else SELL_CHECKS
            verdict = Verdict(stored.approved_count, checks=checks)
        else:
            verdict = Verdict(0, reasons=stored.reasons or ("rejected before",))
        # Answer for the saved intent, in case the repeat differs.
        return self._answer(
            envelope.model_copy(update={"payload": stored.intent}), verdict, decided_at
        )

    def _answer(self, envelope: Envelope[Intent], verdict: Verdict, ts: datetime) -> Envelope[Any]:
        payload: Payload
        if verdict.approved:
            payload = IntentApproved(
                intent=envelope.payload,
                approved_count=Count(verdict.count),
                checks=verdict.checks,
            )
        else:
            payload = IntentRejected(
                intent=envelope.payload,
                reasons=tuple(r[:REASON_LENGTH] for r in verdict.reasons),
            )
        return self._event(payload, ts, envelope.correlation_id)

    def _event(self, payload: Payload, ts: datetime, correlation_id: UUID) -> Envelope[Any]:
        return new_envelope(
            payload, source=Source.RISK, mode=self.mode, correlation_id=correlation_id, ts=ts
        )

    def _log(self, intent: Intent, verdict: Verdict) -> None:
        self.metrics.verdicts.labels("approved" if verdict.approved else "rejected").inc()
        for reason in verdict.reasons:
            self.metrics.failed_checks.labels(reason.split(":", 1)[0]).inc()
        log.info(
            "intent approved" if verdict.approved else "intent rejected",
            intent_id=str(intent.intent_id),
            market=intent.market_ticker,
            requested=str(intent.count),
            approved=verdict.count,
            reasons=list(verdict.reasons or verdict.notes),
        )

    # ----------------------------------------------------------------- loss limits

    async def check_limits(self) -> tuple[list[Envelope[Any]], str | None]:
        """Apply the loss limits now. Returns events, and why buying is impossible if it is."""
        now = self.clock()
        correlation_id = uuid4()
        async with self._store.begin(self.mode) as tx:
            guard = await self._guard(tx, now, correlation_id)
        return [self._event(a, now, correlation_id) for a in guard.alerts], guard.problem

    async def _guard(self, tx: RiskTx, now: datetime, correlation_id: UUID) -> _Guard:
        status = await tx.bot_status()
        bankroll = await tx.bankroll()
        problem = bankroll_problem(bankroll, now, self._config.max_bankroll_age)
        guard = _Guard(status.trading_enabled, bankroll, problem)
        if bankroll is None or problem is not None:
            # Unknown losses: nothing to trip on, and buys are rejected anyway.
            self.metrics.trading_enabled.set(status.trading_enabled)
            return guard

        bankroll = await self._measure_drawdown(tx, bankroll, status.trading_enabled, now)
        guard.bankroll = bankroll
        breach = loss_breach(bankroll, self._limits)
        ours = status.updated_by == ACTOR
        off_for = await tx.last_trip_limit() if ours and not status.trading_enabled else None

        # A drawdown on a day already stopped for daily loss must not restart tomorrow.
        worse = (
            breach is not None and breach.limit == "max_drawdown" and off_for == "max_daily_loss"
        )
        if breach is not None and (status.trading_enabled or worse):
            await tx.set_trading(
                False,
                reason=breach.reason,
                now=now,
                correlation_id=correlation_id,
                limit=breach.limit,
            )
            guard.trading_enabled = False
            guard.alerts.append(self._alert(False, breach.reason))
        elif (
            breach is None
            and off_for == "max_daily_loss"
            and status.tripped_at is not None
            and status.tripped_at.astimezone(UTC).date() < now.astimezone(UTC).date()
        ):
            reason = "new day after a daily loss stop"
            await tx.set_trading(True, reason=reason, now=now, correlation_id=correlation_id)
            guard.trading_enabled = True
            guard.alerts.append(self._alert(True, reason))
        self.metrics.trading_enabled.set(guard.trading_enabled)
        return guard

    async def _measure_drawdown(
        self, tx: RiskTx, bankroll: Bankroll, trading_enabled: bool, now: datetime
    ) -> Bankroll:
        """The bankroll with the right peak: a lower one after a manual restart."""
        equity, peak = bankroll.equity, bankroll.peak_equity
        if trading_enabled and await tx.last_trip_limit() == DRAWDOWN:
            # Trading is on again after a drawdown stop, so someone resumed it.
            await tx.set_baseline(Baseline(equity, peak), now, uuid4())
            return replace(bankroll, peak_equity=equity)
        baseline = await tx.baseline()
        if baseline is None or peak > baseline.all_time_peak:
            return replace(bankroll, peak_equity=max(peak, equity))
        if (equity.amount - baseline.equity.amount) * BASELINE_STEP >= baseline.equity.amount:
            await tx.set_baseline(Baseline(equity, baseline.all_time_peak), now, uuid4())
        return replace(bankroll, peak_equity=max(baseline.equity, equity))

    def _alert(self, enabled: bool, reason: str) -> Alert:
        self.metrics.kill_switch.labels("resume" if enabled else "trip").inc()
        log.warning("kill_switch.resume" if enabled else "kill_switch.trip", reason=reason)
        return Alert(
            severity=AlertSeverity.WARNING if enabled else AlertSeverity.CRITICAL,
            title=f"Trading {'resumed' if enabled else 'stopped'} ({self.mode.value})",
            message=reason,
            dedupe_key=f"kill_switch.{self.mode.value}",
        )

    async def kill(self, reason: str, actor: str = "cli") -> list[Envelope[Any]]:
        """Turn trading off by hand. It stays off until someone resumes it."""
        now = self.clock()
        correlation_id = uuid4()
        async with self._store.begin(self.mode) as tx:
            await tx.set_trading(
                False, reason=reason, now=now, correlation_id=correlation_id, actor=actor
            )
        return [self._event(self._alert(False, reason), now, correlation_id)]


class RiskService:
    """Runs a :class:`RiskEngine` on the bus until :meth:`stop` is called."""

    def __init__(
        self,
        *,
        engine: RiskEngine,
        redis: Redis,
        publisher: Publisher,
        config: RiskServiceSettings,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.engine = engine
        self._redis = redis
        self._publisher = publisher
        self._config = config
        self._sleep = sleep
        self._stop = asyncio.Event()
        self._instance = socket.gethostname()
        self._started_at = engine.clock()
        self._problems: dict[str, str] = {"monitor": "not checked yet"}

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        """Run every loop until stopped. A loop that dies stops the service."""
        tasks = [
            asyncio.create_task(self._loop("books", self._books)),
            asyncio.create_task(self._loop("intents", self._intents)),
            asyncio.create_task(self._every(self._config.monitor_interval, self.monitor)),
            asyncio.create_task(self._every(self._config.heartbeat_interval, self.heartbeat)),
        ]
        stopped = asyncio.create_task(self._stop.wait())
        try:
            done, _ = await asyncio.wait([stopped, *tasks], return_when=asyncio.FIRST_COMPLETED)
            for task in done - {stopped}:
                task.result()
        finally:
            for task in (stopped, *tasks):
                task.cancel()
            for task in (stopped, *tasks):
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    async def _loop(self, name: str, body: Callable[[], Awaitable[None]]) -> None:
        """Run ``body`` forever, restarting it after an error."""
        while True:
            try:
                await body()
            except Exception as exc:
                self._problems[name] = f"{name}: {type(exc).__name__}"
                self.engine.metrics.errors.labels(name).inc()
                log.error("risk loop failed; retrying", loop=name, error=repr(exc))
                await self._sleep(RETRY_SECONDS)

    async def _every(self, interval: float, action: Callable[[], Awaitable[None]]) -> None:
        while True:
            try:
                await action()
            except Exception as exc:
                log.error("periodic task failed", error=repr(exc))
            await self._sleep(interval)

    # ----------------------------------------------------------------- bus

    async def _books(self) -> None:
        # Only new books matter: anything older than now is about to be stale.
        last = "$"
        while True:
            result: Any = await self._redis.xread(
                {Stream.MD_BOOKS.value: last}, count=1000, block=BLOCK_MS
            )
            self._problems.pop("books", None)
            for _, entries in result or []:
                for entry_id, fields in entries:
                    last = entry_id
                    try:
                        envelope = decode_entry(fields)
                    except ValueError:
                        self.engine.metrics.errors.labels("decode").inc()
                        continue
                    if envelope.mode is self.engine.mode and isinstance(envelope.payload, Book):
                        self.engine.note_book(envelope.payload)

    async def _intents(self) -> None:
        with contextlib.suppress(ResponseError):  # the group already exists
            await self._redis.xgroup_create(
                Stream.STRAT_INTENTS.value, GROUP, id="0", mkstream=True
            )
        # Entries read but not acknowledged before a restart or an error come first.
        while await self.process("0"):
            pass
        while True:
            await self.process(">")
            self._problems.pop("intents", None)

    async def process(self, start: str) -> int:
        """Read, judge, answer and acknowledge one batch. Returns how many entries it had."""
        result: Any = await self._redis.xreadgroup(
            GROUP, CONSUMER, {Stream.STRAT_INTENTS.value: start}, count=BATCH, block=BLOCK_MS
        )
        handled = 0
        for _, entries in result or []:
            for entry_id, fields in entries:
                await self._handle(fields)
                await self._redis.xack(Stream.STRAT_INTENTS.value, GROUP, entry_id)
                handled += 1
        return handled

    async def _handle(self, fields: Any) -> None:
        try:
            envelope = decode_entry(fields or {})
        except ValueError as exc:
            self.engine.metrics.errors.labels("decode").inc()
            log.error("unreadable intent dropped", error=repr(exc))
            return
        if not isinstance(envelope.payload, Intent) or envelope.mode is not self.engine.mode:
            log.warning("not an intent for this mode", type=envelope.type, mode=envelope.mode.value)
            return
        # A failure to publish propagates: the entry stays pending and is retried.
        for event in await self.engine.decide(envelope):
            await self._publisher.publish(event)

    # ----------------------------------------------------------------- periodic

    async def monitor(self) -> None:
        try:
            events, problem = await asyncio.wait_for(
                self.engine.check_limits(), self._config.decision_timeout
            )
        except Exception as exc:
            self.engine.metrics.errors.labels("monitor").inc()
            self._problems["monitor"] = f"loss limits not checked: {type(exc).__name__}"
            log.error("loss limits not checked", error=repr(exc))
            return
        if problem is None:
            self._problems.pop("monitor", None)
        else:
            self._problems["monitor"] = problem
        for event in events:
            await self._publisher.publish(event)

    async def heartbeat(self) -> None:
        detail = "; ".join(v for _, v in sorted(self._problems.items()))
        beat = Heartbeat(
            service=Source.RISK,
            instance=self._instance,
            started_at=self._started_at,
            status="degraded" if detail else "ok",
            detail=detail or "all checks running",
        )
        await self._publisher.publish(
            new_envelope(beat, source=Source.RISK, mode=self.engine.mode, ts=self.engine.clock())
        )
