"""Real orders through the Kalshi client (demo exchange only until WP2.6).

**No duplicates.** An order is sent once. After a timeout, a dropped connection,
a 5xx or a 409 the outcome is unknown, so :class:`OutcomeUnknown` is raised and
the order is looked up by its client order id. Kalshi can't be relied on to refuse
a repeat: it may accept an id again once the first order is closed.

**Order groups** are the second layer of the kill switch. Every order joins a
group; if more than its limit fills within 15 seconds, Kalshi cancels the group's
orders and refuses new ones until it is reset. A group only covers one exchange
shard, so there is one per shard.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from common.enums import Action, OrderStatus, Side
from common.logs import get_logger
from common.money import Count, Money
from execution.orders import NewFill, Order, OutcomeUnknown, Report
from kalshi_client.errors import (
    KalshiApiError,
    KalshiError,
    KalshiNotFound,
    KalshiTransportError,
)
from kalshi_client.models import (
    Fill,
    KalshiOrderStatus,
    TimeInForce,
    build_order_request,
)
from kalshi_client.models import Order as KalshiOrder
from kalshi_client.rest import KalshiRestClient

__all__ = ["KalshiVenue"]

log = get_logger(__name__)

GROUP_TRIPPED = "exceeded_order_group_contracts_limit"
GROUP_GONE = "order_group_not_found"
LOOKUP_MARGIN = timedelta(minutes=1)
"""Look this far before the order was saved, in case the clocks differ."""

_STATUS = {
    KalshiOrderStatus.RESTING: OrderStatus.RESTING,
    KalshiOrderStatus.CANCELED: OrderStatus.CANCELED,
    KalshiOrderStatus.EXECUTED: OrderStatus.EXECUTED,
}


class KalshiVenue:
    """Implements :class:`execution.orders.Venue` on a Kalshi environment."""

    def __init__(self, client: KalshiRestClient, *, group_contracts_limit: int) -> None:
        self._client = client
        self._limit = group_contracts_limit
        self._shards: dict[str, int] = {}
        self._groups: dict[int, str] = {}

    # ----------------------------------------------------------------- place

    async def place(self, order: Order) -> Report:
        try:
            shard = await self._shard(order.market_ticker)
            group = await self._group(shard)
        except KalshiError as exc:
            return self._refused(order, f"not sent: {exc}")
        # Taking orders never rest: what can't fill at once is canceled. A sell that
        # takes is also reduce-only, so it can never open a position.
        request = build_order_request(
            ticker=order.market_ticker,
            side=order.side,
            action=order.action,
            price=order.limit_price,
            count=order.count.value,
            client_order_id=order.client_order_id,
            time_in_force=(
                TimeInForce.GOOD_TILL_CANCELED
                if order.post_only
                else TimeInForce.IMMEDIATE_OR_CANCEL
            ),
            post_only=order.post_only,
            order_group_id=group,
            exchange_index=shard,
            reduce_only=not order.post_only and order.action is Action.SELL,
        )
        try:
            created = await self._client.create_order(request)
        except KalshiTransportError as exc:
            raise OutcomeUnknown(str(exc)) from exc
        except KalshiApiError as exc:
            if exc.status >= 500 or exc.status in (408, 409):
                raise OutcomeUnknown(str(exc)) from exc
            if exc.code == GROUP_GONE:
                self._groups.pop(shard, None)
            return self._refused(
                order, f"{exc.code or exc.status}: {exc.message}", exc.code == GROUP_TRIPPED
            )
        except ValueError as exc:  # accepted, but the answer can't be read
            raise OutcomeUnknown(f"unreadable answer: {type(exc).__name__}") from exc

        accepted = Report(
            order.client_order_id,
            OrderStatus.RESTING,
            exchange_order_id=created.order_id,
            ts=datetime.fromtimestamp(created.ts_ms / 1000, UTC),
        )
        if order.post_only and created.fill_count == 0:
            return accepted
        try:
            known = replace(order, exchange_order_id=created.order_id)
            return await self.sync(known) or accepted
        except (KalshiError, ValueError):
            return accepted  # it exists; the monitor reads the details later

    def _refused(self, order: Order, reason: str, tripped: bool = False) -> Report:
        return Report(
            order.client_order_id, OrderStatus.REJECTED, reason=reason, group_tripped=tripped
        )

    async def _shard(self, ticker: str) -> int:
        if ticker not in self._shards:
            self._shards[ticker] = (await self._client.get_market(ticker)).exchange_index
        return self._shards[ticker]

    async def _group(self, shard: int) -> str:
        """This shard's order group: the one from before a restart, or a new one."""
        if shard not in self._groups:
            for group in await self._client.get_order_groups():
                if group.exchange_index == shard and group.contracts_limit_fp == self._limit:
                    self._groups[shard] = group.id
                    break
            else:
                created = await self._client.create_order_group(self._limit, shard)
                self._groups[shard] = created.order_group_id
        return self._groups[shard]

    # ----------------------------------------------------------------- follow

    async def sync(self, order: Order) -> Report | None:
        found = await self._find(order)
        return None if found is None else await self._read(order, found)

    async def _find(self, order: Order) -> KalshiOrder | None:
        if order.exchange_order_id is not None:
            try:
                return await self._client.get_order(order.exchange_order_id)
            except KalshiNotFound:
                return None  # reads can lag writes
        async for candidate in self._client.iter_orders(
            ticker=order.market_ticker, min_ts=order.created_at - LOOKUP_MARGIN
        ):
            if candidate.client_order_id == str(order.client_order_id):
                return candidate
        return None

    async def _read(self, order: Order, found: KalshiOrder) -> Report:
        fills: tuple[NewFill, ...] = ()
        if found.fill_count_fp > order.filled.value:
            fills = await self._fills(order, found.order_id)
        return Report(
            order.client_order_id,
            _STATUS[found.status],
            exchange_order_id=found.order_id,
            fills=fills,
            filled=found.fill_count_fp,
        )

    async def _fills(self, order: Order, order_id: str) -> tuple[NewFill, ...]:
        return tuple([_fill(order, f) async for f in self._client.iter_fills(order_id)])

    # ----------------------------------------------------------------- cancel

    async def cancel(self, order: Order, reason: str) -> Report | None:
        if order.exchange_order_id is None:
            found = await self._find(order)
            if found is None:
                return None
            order = replace(order, exchange_order_id=found.order_id)
        assert order.exchange_order_id is not None
        try:
            answer = await self._client.cancel_order(order.exchange_order_id, order.market_ticker)
        except KalshiNotFound:
            return await self.sync(order)  # filled or canceled already
        filled = max(order.count.value - answer.reduced_by, Decimal(0))
        fills: tuple[NewFill, ...] = ()
        if filled > order.filled.value:
            fills = await self._fills(order, order.exchange_order_id)
        return Report(
            order.client_order_id,
            OrderStatus.CANCELED,
            exchange_order_id=order.exchange_order_id,
            fills=fills,
            filled=filled,
            reason=reason,
        )

    async def cancel_everything(self) -> int:
        resting = [o async for o in self._client.iter_orders(status="resting")]
        canceled = 0
        failure: KalshiError | None = None
        for order in resting:
            try:
                await self._client.cancel_order(order.order_id, order.ticker)
                canceled += 1
            except KalshiNotFound:
                pass  # finished in the meantime
            except KalshiError as exc:  # still try the others
                log.error("could not cancel", order_id=order.order_id, error=repr(exc))
                failure = exc
        if failure is not None:
            raise failure
        return canceled

    async def resting_ids(self) -> list[UUID]:
        ids = []
        async for order in self._client.iter_orders(status="resting"):
            try:
                ids.append(UUID(order.client_order_id or ""))
            except ValueError:
                continue  # placed by hand
        return ids

    def held(self) -> list[UUID]:
        return []

    async def trading_resumed(self) -> None:
        """Reset our groups, in case one was triggered. Only a person or the risk
        engine turns trading back on, so the cap never lifts by itself."""
        for group in await self._client.get_order_groups():
            if group.contracts_limit_fp == self._limit:
                await self._client.reset_order_group(group.id, group.exchange_index)


def _fill(order: Order, fill: Fill) -> NewFill:
    if fill.created_time is None:
        raise ValueError(f"fill {fill.fill_id} has no time")
    yes = fill.yes_price_dollars
    return NewFill(
        fill_id=fill.fill_id,
        price=yes if order.side is Side.YES else yes.complement(),
        count=Count(fill.count_fp),
        fee=Money.quantize(fill.fee_cost),
        is_taker=fill.is_taker,
        ts=fill.created_time,
    )
