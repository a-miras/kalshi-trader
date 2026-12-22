"""The order manager: what to place, what to cancel, and saving the results.

No Redis here: methods return the events to publish. It works the same for the
paper simulator and for Kalshi; only the :class:`~execution.orders.Venue` differs.

**At most one order per approval.** The order is saved as ``submitted`` before it
is sent, under an id derived from the intent. If the answer is lost, or the
service stops in between, the order is looked up and never sent again. If it
can't be found for ``unconfirmed_seconds`` it is marked rejected, and the sweep
keeps looking for a while in case it shows up late.

**Cancels** a resting order when trading is off, its market closed, or (for a buy)
its forecast expired or was replaced.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from common.enums import AlertSeverity, OrderStatus, Source
from common.events import (
    Alert,
    Envelope,
    Fill,
    IntentApproved,
    OrderUpdate,
    Payload,
    new_envelope,
)
from common.logs import correlation_context, get_logger
from execution.config import ExecutionSettings
from execution.metrics import Metrics
from execution.orders import UNCONFIRMED, WORKING, Order, OutcomeUnknown, Report, Venue
from execution.store import ExecutionStore

__all__ = ["OrderManager"]

log = get_logger(__name__)

LATE = timedelta(minutes=10)
"""How long the sweep keeps looking for an order we gave up on."""
Events = list[Envelope[Any]]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class OrderManager:
    def __init__(
        self,
        *,
        store: ExecutionStore,
        venue: Venue,
        config: ExecutionSettings,
        metrics: Metrics | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._store = store
        self._venue = venue
        self._config = config
        self.mode = store.mode
        self.metrics = metrics or Metrics()
        self.clock = clock
        self._placing: set[UUID] = set()
        """Orders being sent right now; the monitor leaves them alone."""
        self._unsaved: list[Report] = []
        """Reports not in the database yet. Kept so an outage can't lose a paper fill."""
        self._was_enabled: bool | None = None

    # ----------------------------------------------------------------- approvals

    async def approve(self, envelope: Envelope[IntentApproved]) -> Events:
        """Place the order for an approval, unless there already is one."""
        started = time.monotonic()
        with correlation_context(envelope.correlation_id):
            now = self.clock()
            submitted = await self._store.submit(envelope, now, self._config.max_approval_age)
            if submitted is None:
                self.metrics.errors.labels("approvals").inc()
                log.error(
                    "approval without a saved decision ignored",
                    intent_id=str(envelope.payload.intent.intent_id),
                )
                return []
            order = submitted.order
            events = self._events([submitted.event], order.correlation_id)
            if not submitted.is_new:
                log.warning("approval seen again", client_order_id=str(order.client_order_id))
                return events
            self._placing.add(order.client_order_id)
            try:
                report = await self._venue.place(order)
            except OutcomeUnknown as exc:
                self.metrics.unknown.inc()
                log.warning(
                    "no clear answer; looking the order up",
                    client_order_id=str(order.client_order_id),
                    error=str(exc),
                )
                return events
            finally:
                self._placing.discard(order.client_order_id)
                self.metrics.latency.observe(time.monotonic() - started)
            self._unsaved.append(report)
            return events + await self.flush()

    # ----------------------------------------------------------------- results

    async def record(self, reports: list[Report]) -> Events:
        """Save reports that came from market data (paper fills)."""
        self._unsaved.extend(reports)
        return await self.flush()

    async def flush(self) -> Events:
        """Save every waiting report, oldest first. What fails stays for the next try."""
        events: Events = []
        while self._unsaved:
            report = self._unsaved[0]
            saved = await self._save(report)
            # Another task may have saved it during the await; applying twice is harmless.
            if self._unsaved and self._unsaved[0] is report:
                self._unsaved.pop(0)
            events += saved
        return events

    async def _save(self, report: Report) -> Events:
        now = self.clock()
        correlation_id, payloads = await self._store.apply(report, now)
        if report.group_tripped:
            reason = "Kalshi's order group limit was hit"
            await self._store.stop_trading(reason, now)
            payloads.append(
                Alert(
                    severity=AlertSeverity.CRITICAL,
                    title=f"Trading stopped ({self.mode.value})",
                    message=(
                        f"{reason}: more than {self._config.group_contracts_limit} contracts "
                        "filled within 15 seconds. Resume trading to reset it."
                    ),
                    dedupe_key=f"kill_switch.{self.mode.value}",
                )
            )
        return self._events(payloads, correlation_id)

    def _events(self, payloads: Sequence[Payload], correlation_id: UUID) -> Events:
        now = self.clock()
        events: Events = []
        for payload in payloads:
            if isinstance(payload, OrderUpdate):
                self.metrics.orders.labels(payload.status.value).inc()
                log.info(
                    "order " + payload.status.value,
                    client_order_id=str(payload.client_order_id),
                    market=payload.market_ticker,
                    filled=str(payload.filled_count),
                    count=str(payload.count),
                    reason=payload.reason,
                )
            elif isinstance(payload, Fill):
                self.metrics.fills.labels("taker" if payload.is_taker else "maker").inc()
            events.append(
                new_envelope(
                    payload,
                    source=Source.EXECUTION,
                    mode=self.mode,
                    correlation_id=correlation_id,
                    ts=now,
                )
            )
        return events

    # ----------------------------------------------------------------- monitor

    async def monitor(self) -> tuple[Events, str | None]:
        """Check the kill switch and every working order. Returns events, and what
        went wrong if something did."""
        events = await self.flush()
        problem = await self._follow_switch()
        # `cancel-all` runs in its own process, so the simulator hasn't heard of it.
        for order in await self._store.closed(self._venue.held()):
            await self._venue.cancel(order, "canceled elsewhere")
        now = self.clock()
        working = await self._store.working(now)
        self.metrics.working.set(len(working))
        for item in working:
            order = item.order
            if order.client_order_id in self._placing:
                continue
            with correlation_context(order.correlation_id):
                try:
                    events += await self._follow(order, item.cancel_reason, now)
                except Exception as exc:  # one bad order must not stop the others
                    self.metrics.errors.labels("order").inc()
                    log.error(
                        "order not checked",
                        client_order_id=str(order.client_order_id),
                        exc_info=True,
                    )
                    problem = f"order not checked: {type(exc).__name__}"
        return events, problem

    async def _follow_switch(self) -> str | None:
        enabled = await self._store.trading_enabled()
        if enabled is self._was_enabled:
            return None
        try:
            if not enabled:
                count = await self._venue.cancel_everything()
                log.warning("trading is off; resting orders canceled", canceled=count)
            elif self._was_enabled is False:
                await self._venue.trading_resumed()
        except Exception as exc:  # tried again at the next check
            self.metrics.errors.labels("monitor").inc()
            log.error("kill switch change not finished", error=repr(exc))
            return f"kill switch change not finished: {type(exc).__name__}"
        self._was_enabled = enabled
        return None

    async def _follow(self, order: Order, cancel_reason: str | None, now: datetime) -> Events:
        if cancel_reason is not None:
            self.metrics.cancels.labels(cancel_reason).inc()
            report = await self._venue.cancel(order, cancel_reason)
        else:
            report = await self._venue.sync(order)
        if report is not None:
            return await self.record([report])
        if (
            order.status is OrderStatus.SUBMITTED
            and now - order.created_at > self._config.unconfirmed
        ):
            reason = f"{UNCONFIRMED}: the exchange never confirmed this order"
            alert = Alert(
                severity=AlertSeverity.WARNING,
                title=f"Order not confirmed ({self.mode.value})",
                message=f"{order.market_ticker}: {reason}. It was not sent again.",
                dedupe_key=f"unconfirmed.{order.client_order_id}",
            )
            events = await self.record(
                [Report(order.client_order_id, OrderStatus.REJECTED, reason=reason)]
            )
            return events + self._events([alert], order.correlation_id)
        return []

    # ----------------------------------------------------------------- sweep

    async def sweep(self) -> Events:
        """Find orders that exist on the exchange although we consider them finished."""
        events: Events = []
        strays = await self._store.closed(await self._venue.resting_ids())
        late = await self._store.unconfirmed(self.clock() - LATE)
        for order in {o.client_order_id: o for o in (*strays, *late)}.values():
            report = await self._venue.sync(order)
            if report is None:
                continue
            log.warning("found an order late", client_order_id=str(order.client_order_id))
            if report.status in WORKING:
                self.metrics.cancels.labels("found late").inc()
                report = await self._venue.cancel(order, "found after we gave up on it") or report
            events += await self.record([report])
        return events

    # ----------------------------------------------------------------- shutdown

    async def cancel_all(self, reason: str, *, everything: bool = True) -> Events:
        """Cancel our orders now, after everything else on the account if asked to.

        A failure doesn't stop the rest; it is raised at the end.
        """
        events: Events = []
        failure: Exception | None = None
        if everything:
            try:
                await self._venue.cancel_everything()
            except Exception as exc:
                log.error("could not cancel everything", error=repr(exc))
                failure = exc
        events += await self.flush()
        for item in await self._store.working(self.clock()):
            try:
                report = await self._venue.cancel(item.order, reason)
                if report is not None:
                    events += await self.record([report])
            except Exception as exc:
                log.error(
                    "could not cancel",
                    client_order_id=str(item.order.client_order_id),
                    error=repr(exc),
                )
                failure = exc
        if failure is not None:
            raise failure
        return events
