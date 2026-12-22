"""Order lifecycle check on the Kalshi DEMO exchange (WP1.6 acceptance test).

Run with ``make demo-check``. The demo URL is hard-coded, and it refuses to run
unless ``KALSHI_ENV=demo``, so it can never reach production. It goes through the
same code as the service, without a database:

1. **Rest:** a waiting order for 1 contract at $0.01, inside an order group.
2. **Lost answer:** the answer to that order is thrown away, as in a timeout. The
   order must then be found by its client order id, and exist exactly once.
3. **Cancel:** and confirm nothing filled.
4. **Fill:** buy 1 contract at the best price and read back the fill and its fee,
   then sell it again if someone is bidding. Skipped if nothing is on offer.

Demo money is not real.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from common.config import KALSHI_URLS, Settings, load_settings
from common.enums import Action, KalshiEnv, OrderStatus, Side
from common.logs import configure_logging
from common.money import Count, Price
from execution.config import load_execution_settings
from execution.kalshi import KalshiVenue
from execution.orders import WORKING, Order, OutcomeUnknown, Report, client_order_id_for
from kalshi_client.errors import KalshiError, KalshiTransportError
from kalshi_client.models import CreateOrderRequest, CreateOrderResponse, Market
from kalshi_client.rest import KalshiRestClient
from kalshi_client.signer import Signer

__all__ = ["CheckError", "LossyClient", "main", "run_check"]

DEMO_REST_URL = KALSHI_URLS[KalshiEnv.DEMO][0]
ONE_CENT = Price("0.01")
Sleep = Callable[[float], Awaitable[None]]


class CheckError(Exception):
    """The check failed, or something the user needs to fix."""


class LossyClient(KalshiRestClient):
    """A client that can lose the answer to an order that did reach Kalshi."""

    lose_next = False

    async def create_order(self, order: CreateOrderRequest) -> CreateOrderResponse:
        answer = await super().create_order(order)
        if self.lose_next:
            self.lose_next = False
            raise KalshiTransportError("answer thrown away by the check")
        return answer


def _order(market: Market, price: Price, action: Action, *, post_only: bool) -> Order:
    intent_id = uuid4()
    return Order(
        client_order_id=client_order_id_for(intent_id),
        intent_id=intent_id,
        market_ticker=market.ticker,
        side=Side.YES,
        action=action,
        limit_price=price,
        count=Count(1),
        filled=Count.zero(),
        post_only=post_only,
        status=OrderStatus.SUBMITTED,
        exchange_order_id=None,
        created_at=datetime.now(UTC),
        correlation_id=uuid4(),
    )


async def _until(
    venue: KalshiVenue, order: Order, wanted: Callable[[Report], bool], what: str, sleep: Sleep
) -> Report:
    """Kalshi's reads can lag its writes, so look a few times."""
    for attempt in range(10):
        report = await venue.sync(order)
        if report is not None and wanted(report):
            return report
        await sleep(0.25 * (attempt + 1))
    raise CheckError(f"{what}: Kalshi did not show it in time")


async def _pick(client: KalshiRestClient, ticker: str | None) -> Market:
    if ticker is not None:
        return await client.get_market(ticker)
    balance = await client.get_balance()
    fallback: Market | None = None
    async for market in client.iter_markets(status="open", limit=200):
        ask, bid = market.yes_ask_dollars, market.yes_bid_dollars
        if balance.shard_balance(market.exchange_index) < 1:
            continue
        if ask is not None and ask <= Price("0.02"):
            continue
        # Someone on both sides, so that step 4 can buy and sell.
        if ask is not None and bid is not None and bid >= ONE_CENT and ask < Price("0.99"):
            return market
        fallback = fallback or market
    if fallback is None:
        raise CheckError("no suitable open demo market found; pass --ticker")
    return fallback


async def run_check(
    client: LossyClient,
    *,
    ticker: str | None = None,
    group_contracts_limit: int = 1000,
    sleep: Sleep = asyncio.sleep,
) -> dict[str, Any]:
    """Run every step and return a summary. Raises :class:`CheckError` if one fails."""
    venue = KalshiVenue(client, group_contracts_limit=group_contracts_limit)
    market = await _pick(client, ticker)
    resting = _order(market, ONE_CENT, Action.BUY, post_only=True)

    client.lose_next = True
    try:
        refused = await venue.place(resting)
    except OutcomeUnknown:
        pass
    else:
        raise CheckError(f"the order was not accepted: {refused.reason}")
    found = await _until(
        venue, resting, lambda r: r.status is OrderStatus.RESTING, "resting order", sleep
    )
    resting = replace(resting, exchange_order_id=found.exchange_order_id)
    try:
        copies = [
            o
            async for o in client.iter_orders(ticker=market.ticker, status="resting")
            if o.client_order_id == str(resting.client_order_id)
        ]
        if len(copies) != 1:
            raise CheckError(f"expected exactly 1 order on Kalshi, found {len(copies)}")
    finally:
        await venue.cancel(resting, "demo check")
    canceled = await _until(
        venue, resting, lambda r: r.status is OrderStatus.CANCELED, "canceled order", sleep
    )
    summary: dict[str, Any] = {
        "environment": "demo",
        "market": market.ticker,
        "found_after_lost_answer": True,
        "copies_on_kalshi": 1,
        "status_after_cancel": canceled.status.value,
        "filled_before_cancel": format(canceled.filled or 0, "f"),
    }
    summary["fill"] = await _fill_step(venue, client, market, sleep)
    return summary


async def _fill_step(
    venue: KalshiVenue, client: KalshiRestClient, market: Market, sleep: Sleep
) -> dict[str, Any] | str:
    book = await client.get_orderbook(market.ticker)
    if not book.no:
        return "skipped: nothing on offer"
    bought = await _taken(venue, _order(market, book.no[-1].price.complement(), Action.BUY,
                                        post_only=False), sleep)  # fmt: skip
    if not bought.fills:
        return "skipped: the offer was gone"
    result: dict[str, Any] = {"bought": _describe(bought)}
    if book.yes:
        sold = await _taken(
            venue, _order(market, book.yes[-1].price, Action.SELL, post_only=False), sleep
        )
        result["sold"] = _describe(sold) if sold.fills else "the bid was gone"
    return result


async def _taken(venue: KalshiVenue, order: Order, sleep: Sleep) -> Report:
    """Send an order that takes, and wait until it is final with all its fills."""
    report = await venue.place(order)
    if report.status is OrderStatus.REJECTED:
        raise CheckError(f"the order was refused: {report.reason}")
    known = replace(order, exchange_order_id=report.exchange_order_id)
    return await _until(
        venue,
        known,
        lambda r: (
            r.status not in WORKING and sum(f.count.value for f in r.fills) == (r.filled or 0)
        ),
        "finished order",
        sleep,
    )


def _describe(report: Report) -> list[dict[str, str]]:
    return [{"price": str(f.price), "count": str(f.count), "fee": str(f.fee)} for f in report.fills]


def _client(settings: Settings) -> LossyClient:
    if settings.kalshi_env is not KalshiEnv.DEMO:
        raise CheckError(f"refusing to run: KALSHI_ENV={settings.kalshi_env}, needs demo")
    if not settings.kalshi_key_id or not settings.kalshi_private_key_path:
        raise CheckError(
            "set KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PATH for a demo key "
            "(see docs/runbooks/kalshi-demo-key.md)"
        )
    signer = Signer.from_file(settings.kalshi_key_id, settings.kalshi_private_key_path)
    return LossyClient(DEMO_REST_URL, signer)  # demo URL hard-coded on purpose


def main(ticker: str | None = None) -> int:
    configure_logging("demo-check", level="WARNING", json=False, stream=sys.stderr)

    async def run() -> dict[str, Any]:
        async with _client(load_settings()) as client:
            limit = load_execution_settings().group_contracts_limit
            return await run_check(client, ticker=ticker, group_contracts_limit=limit)

    try:
        summary = asyncio.run(run())
    except (CheckError, KalshiError, OutcomeUnknown, FileNotFoundError) as exc:
        sys.stderr.write(f"FAILED: {exc}\n")
        return 1
    sys.stdout.write(json.dumps(summary, indent=2) + "\n")
    sys.stdout.write("OK: one order's whole life worked on the Kalshi demo exchange.\n")
    return 0
