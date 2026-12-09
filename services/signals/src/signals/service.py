"""The signals service: runs each provider on its cron schedule.

For every run:

1. ``provider.fetch(now)`` (abandoned after ``fetch_timeout``). A provider
   reports stations that failed in ``errors``; the others still count.
2. Repeats are dropped. A signal is a repeat when a signal with the same
   provider, name, subject, ``valid_from`` and content was already stored. The
   content hash goes into ``values["content_hash"]``, so the check survives
   restarts. An unchanged forecast is stored again once its last copy is
   ``keep_alive`` old, so the table shows it was still current.
3. New signals are saved to ``raw_signals``, then published as ``signal.raw``
   on ``sig.raw``. If the save fails nothing is published or remembered, and the
   next run tries again.

Every provider runs once at start-up, then on its schedule (UTC). A heartbeat
goes to ``sys.heartbeats``: ``degraded`` while any job's last run failed for
some station.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import socket
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol

from cronsim import CronSim

from common.bus import Publisher
from common.enums import Mode, Source, Stream
from common.events import Heartbeat, Payload, RawSignal, new_envelope
from common.logs import get_logger
from common.protocols import SignalProvider
from signals.metrics import Metrics
from signals.store import CONTENT_HASH, SignalStore

__all__ = ["PUBLISHES", "RunResult", "ScheduledProvider", "SignalsService", "content_hash"]

log = get_logger(__name__)

REMEMBER = timedelta(days=8)
"""How long stored keys are remembered (NWS keeps 7 days of observations)."""

Clock = Callable[[], datetime]
Sleep = Callable[[float], Awaitable[None]]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class ScheduledProvider(SignalProvider, Protocol):
    """A :class:`~common.protocols.SignalProvider` with what the service needs to run it."""

    @property
    def product(self) -> str:
        """The signal ``name`` this provider writes, e.g. ``observation``."""
        ...

    @property
    def job(self) -> str:
        """Unique name for logs and metrics, e.g. ``nws.observation``."""
        ...

    @property
    def errors(self) -> dict[str, str]:
        """Subjects that failed in the last fetch, with the reason."""
        ...

    @property
    def keep_alive(self) -> timedelta | None: ...

    def saved(self, stored: Iterable[tuple[str, str, datetime]]) -> None:
        """``(name, subject, valid_from)`` of stored signals."""
        ...


class RunResult(StrEnum):
    OK = "ok"
    PARTIAL = "partial"
    """Some subjects failed; the rest were stored."""
    FAILED = "failed"


@dataclass(slots=True)
class _JobState:
    last_result: RunResult | None = None
    last_run: datetime | None = None
    detail: str = ""


def content_hash(values: Mapping[str, object]) -> str:
    """A stable hash of a signal's values (ignoring any existing hash)."""
    data = {k: v for k, v in values.items() if k != CONTENT_HASH}
    text = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:32]


_Key = tuple[str, str, str, datetime, str]
_Series = tuple[str, str, str]


class SignalsService:
    """Runs until :meth:`stop` is called."""

    def __init__(
        self,
        *,
        providers: Sequence[ScheduledProvider],
        store: SignalStore,
        publisher: Publisher,
        mode: Mode,
        metrics: Metrics | None = None,
        fetch_timeout: float = 300.0,
        heartbeat_interval: float = 30.0,
        clock: Clock = _utc_now,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        jobs = [p.job for p in providers]
        if len(set(jobs)) != len(jobs):
            raise ValueError(f"duplicate provider jobs: {jobs}")
        self.providers = tuple(providers)
        self._store = store
        self._publisher = publisher
        self.mode = mode
        self.metrics = metrics or Metrics()
        self._fetch_timeout = fetch_timeout
        self._heartbeat_interval = heartbeat_interval
        self._clock = clock
        self._sleep = sleep
        self._instance = socket.gethostname()
        self._started_at = clock()
        self._stop = asyncio.Event()
        self._seen: dict[_Key, datetime] = {}
        self._last_stored: dict[_Series, datetime] = {}
        self.state = {p.job: _JobState() for p in providers}
        self._keep_alive = {(p.name, p.product): p.keep_alive for p in providers}

    def stop(self) -> None:
        self._stop.set()

    # ----------------------------------------------------------------- start-up

    async def prime(self) -> int:
        """Load recently stored keys, so a restart doesn't store repeats."""
        since = self._clock() - REMEMBER
        loaded = 0
        for provider_name in {p.name for p in self.providers}:
            keys = await self._store.recent(provider_name, since)
            stored = []
            for k in keys:
                if k.content_hash is not None:
                    self._seen[(k.provider, k.name, k.subject, k.valid_from, k.content_hash)] = (
                        k.fetched_at
                    )
                self._note_stored((k.provider, k.name, k.subject), k.fetched_at)
                stored.append((k.name, k.subject, k.valid_from))
            for provider in self.providers:
                if provider.name == provider_name:
                    provider.saved(stored)
            loaded += len(keys)
        log.info("signals primed", stored_keys=loaded)
        return loaded

    # ----------------------------------------------------------------- one run

    async def run_once(self, provider: ScheduledProvider) -> int:
        """Fetch, store and publish once. Returns how many signals were stored."""
        job = provider.job
        state = self.state[job]
        now = self._clock()
        state.last_run = now
        started = time.monotonic()
        try:
            signals = await asyncio.wait_for(provider.fetch(now), self._fetch_timeout)
        except Exception as exc:
            return self._finish(provider, RunResult.FAILED, f"fetch: {exc!r}", started)

        new = self._new_signals(signals)
        self.metrics.unchanged.labels(job).inc(len(signals) - len(new))
        if new:
            try:
                await self._store.save(new)
            except Exception as exc:
                return self._finish(provider, RunResult.FAILED, f"store: {exc!r}", started)
            for signal in new:
                key = _key(signal)
                self._seen[key] = signal.fetched_at
                self._note_stored(key[:3], signal.fetched_at)
            provider.saved((s.name, s.subject, s.valid_from) for s in new)
            self.metrics.stored.labels(job).inc(len(new))
            for signal in new:
                try:
                    await self._publish(signal)
                except Exception as exc:  # stored already; consumers can read the table
                    log.error("publishing signal failed", job=job, error=repr(exc))
                    break
        self._forget_old(now)

        errors = dict(provider.errors)
        for subject in errors:
            self.metrics.station_errors.labels(job, subject).inc()
        if errors and not signals:
            result = RunResult.FAILED
        elif errors:
            result = RunResult.PARTIAL
        else:
            result = RunResult.OK
        detail = "; ".join(f"{s}: {e}" for s, e in sorted(errors.items()))
        self._finish(provider, result, detail, started, stored=len(new), fetched=len(signals))
        return len(new)

    def _finish(
        self,
        provider: ScheduledProvider,
        result: RunResult,
        detail: str,
        started: float,
        *,
        stored: int = 0,
        fetched: int = 0,
    ) -> int:
        job = provider.job
        state = self.state[job]
        state.last_result = result
        state.detail = detail
        self.metrics.runs.labels(job, result.value).inc()
        self.metrics.duration.labels(job).observe(time.monotonic() - started)
        if result is RunResult.OK:
            self.metrics.last_success.labels(job).set(self._clock().timestamp())
            log.info("signals run", job=job, fetched=fetched, stored=stored)
        else:
            log.warning("signals run", job=job, result=result.value, stored=stored, detail=detail)
        return stored

    def _new_signals(self, signals: Sequence[RawSignal]) -> list[RawSignal]:
        new: list[RawSignal] = []
        batch: set[_Key] = set()
        for signal in signals:
            values = dict(signal.values)
            values[CONTENT_HASH] = content_hash(values)
            signal = signal.model_copy(update={"values": values})
            key = _key(signal)
            if key in batch:
                continue
            if key in self._seen and not self._due_again(signal, key):
                continue
            batch.add(key)
            new.append(signal)
        return new

    def _due_again(self, signal: RawSignal, key: _Key) -> bool:
        """An unchanged signal is stored again once its last copy is keep_alive old."""
        keep_alive = self._keep_alive.get((signal.provider, signal.name))
        if keep_alive is None:
            return False
        last = self._last_stored.get(key[:3])
        return last is None or signal.fetched_at - last >= keep_alive

    def _note_stored(self, series: _Series, fetched_at: datetime) -> None:
        last = self._last_stored.get(series)
        if last is None or fetched_at > last:
            self._last_stored[series] = fetched_at

    def _forget_old(self, now: datetime) -> None:
        cutoff = now - REMEMBER
        for key in [k for k, at in self._seen.items() if at < cutoff]:
            del self._seen[key]

    async def _publish(self, payload: Payload) -> None:
        await self._publisher.publish(
            new_envelope(payload, source=Source.SIGNALS, mode=self.mode, ts=self._clock())
        )

    # ----------------------------------------------------------------- loops

    async def run(self) -> None:
        """Prime, then run every provider now and on its schedule until stopped."""
        await self.prime()
        tasks = [asyncio.create_task(self._job_loop(p), name=p.job) for p in self.providers]
        tasks.append(asyncio.create_task(self._heartbeat_loop(), name="heartbeat"))
        try:
            await self._stop.wait()
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def _job_loop(self, provider: ScheduledProvider) -> None:
        while True:
            try:
                await self.run_once(provider)
            except Exception as exc:  # never let one job's bug stop the others
                log.error("signals job crashed", job=provider.job, error=repr(exc))
            await self._sleep(seconds_until_next(provider.schedule, self._clock()))

    async def _heartbeat_loop(self) -> None:
        while True:
            try:
                await self.heartbeat()
            except Exception as exc:
                log.error("heartbeat failed", error=repr(exc))
            await self._sleep(self._heartbeat_interval)

    async def heartbeat(self) -> None:
        unhealthy = {
            job: s for job, s in self.state.items() if s.last_result not in (None, RunResult.OK)
        }
        detail = (
            "all jobs ok"
            if not unhealthy
            else "; ".join(
                f"{job} {s.last_result}: {s.detail}"[:300] for job, s in sorted(unhealthy.items())
            )
        )
        await self._publish(
            Heartbeat(
                service=Source.SIGNALS,
                instance=self._instance,
                started_at=self._started_at,
                status="degraded" if unhealthy else "ok",
                detail=detail,
            )
        )


def seconds_until_next(schedule: str, now: datetime) -> float:
    """Seconds from ``now`` until the next time ``schedule`` (cron, UTC) fires."""
    now = now.astimezone(UTC)
    # CronSim yields times strictly after its start, so a run that ends right on a
    # boundary waits for the next one instead of repeating.
    upcoming = next(CronSim(schedule, now.replace(microsecond=0)))
    return max((upcoming - now).total_seconds(), 0.0)


def _key(signal: RawSignal) -> _Key:
    digest = signal.values.get(CONTENT_HASH)
    return (signal.provider, signal.name, signal.subject, signal.valid_from, str(digest))


# Streams this service writes, for documentation and tests.
PUBLISHES = (Stream.SIG_RAW, Stream.SYS_HEARTBEATS)
