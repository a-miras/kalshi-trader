"""Phase 0 gate: place and cancel one order on the Kalshi DEMO exchange.

Run with ``make demo-order`` (or ``uv run python -m kalshi_client.demo_place_cancel``).

What it does:

1. Refuses to run unless ``KALSHI_ENV=demo``. The demo URL is also hard-coded,
   so this script can never reach production.
2. Checks the exchange status and shows your demo balance.
3. Picks an open market on an exchange shard that holds your balance
   (Kalshi tracks balances per shard), or uses ``--ticker``.
4. Places 1 contract: buy YES at $0.01, post-only, good-till-canceled. That is
   far below the market, so it rests on the book instead of filling.
5. Confirms it is resting, cancels it, and confirms it is canceled.

Demo money is not real. Needs ``KALSHI_KEY_ID`` and ``KALSHI_PRIVATE_KEY_PATH``
for a demo key (see docs/runbooks/kalshi-demo-key.md).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from common.config import KALSHI_URLS, Settings, load_settings
from common.enums import Action, KalshiEnv, Side
from common.logs import configure_logging
from common.money import Price
from kalshi_client.errors import KalshiError, KalshiNotFound
from kalshi_client.models import (
    Balance,
    KalshiOrderStatus,
    Market,
    Order,
    TimeInForce,
    build_order_request,
)
from kalshi_client.rest import KalshiRestClient
from kalshi_client.signer import Signer

__all__ = ["DEMO_REST_URL", "main", "place_and_cancel"]

DEMO_REST_URL = KALSHI_URLS[KalshiEnv.DEMO][0]
ORDER_PRICE = Price("0.01")
Sleep = Callable[[float], Awaitable[None]]


class DemoScriptError(Exception):
    """Something the user needs to fix (configuration, no market, unexpected state)."""


def _client_for_demo(settings: Settings) -> KalshiRestClient:
    if settings.kalshi_env is not KalshiEnv.DEMO:
        raise DemoScriptError(
            f"refusing to run: KALSHI_ENV={settings.kalshi_env}. This script only runs on demo."
        )
    if not settings.kalshi_key_id or not settings.kalshi_private_key_path:
        raise DemoScriptError(
            "set KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PATH for a demo key "
            "(see docs/runbooks/kalshi-demo-key.md)"
        )
    signer = Signer.from_file(settings.kalshi_key_id, settings.kalshi_private_key_path)
    return KalshiRestClient(DEMO_REST_URL, signer)  # demo URL hard-coded on purpose


def _suitable(market: Market, balance: Balance) -> bool:
    # A post-only bid at $0.01 must not cross: skip markets whose YES ask is at or below it.
    ask = market.yes_ask_dollars
    if ask is not None and ask <= Price("0.02"):
        return False
    # Balances are per exchange shard: the order can only use its market's shard.
    return balance.shard_balance(market.exchange_index) >= ORDER_PRICE.dollars


async def _pick_market(client: KalshiRestClient, ticker: str | None, balance: Balance) -> Market:
    if ticker:
        market = await client.get_market(ticker)
        if market.status not in ("active", "open"):
            raise DemoScriptError(f"market {ticker} is not open (status {market.status})")
        if balance.shard_balance(market.exchange_index) < ORDER_PRICE.dollars:
            raise DemoScriptError(
                f"market {ticker} is on exchange shard {market.exchange_index}, "
                "where your demo balance is too low; pick a market on a funded shard"
            )
        return market
    async for market in client.iter_markets(status="open", limit=200):
        if _suitable(market, balance):
            return market
    funded = [s.exchange_index for s in balance.balance_breakdown if s.balance > 0]
    raise DemoScriptError(
        f"no open demo market on a funded exchange shard (funded: {funded}); pass --ticker"
    )


async def _wait_for_status(
    client: KalshiRestClient,
    order_id: str,
    wanted: KalshiOrderStatus,
    sleep: Sleep,
    attempts: int = 10,
) -> Order:
    """Kalshi's reads can lag writes, so poll briefly for the expected state."""
    last: Order | None = None
    for attempt in range(attempts):
        try:
            last = await client.get_order(order_id)
            if last.status is wanted:
                return last
        except KalshiNotFound:
            pass  # not visible yet
        await sleep(0.25 * (attempt + 1))
    seen = last.status.value if last else "not found"
    raise DemoScriptError(f"order {order_id} did not reach {wanted.value} (last seen: {seen})")


async def place_and_cancel(
    client: KalshiRestClient,
    *,
    ticker: str | None = None,
    sleep: Sleep = asyncio.sleep,
    client_order_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Run the place-and-cancel round trip and return a summary."""
    status = await client.get_exchange_status()
    if not (status.exchange_active and status.trading_active):
        raise DemoScriptError("demo exchange is not trading right now; try again later")
    balance = await client.get_balance()
    market = await _pick_market(client, ticker, balance)

    cid = client_order_id or uuid.uuid4()
    request = build_order_request(
        ticker=market.ticker,
        side=Side.YES,
        action=Action.BUY,
        price=ORDER_PRICE,
        count=1,
        client_order_id=cid,
        time_in_force=TimeInForce.GOOD_TILL_CANCELED,
        post_only=True,
        exchange_index=market.exchange_index,
    )
    created = await client.create_order(request)
    try:
        resting = await _wait_for_status(client, created.order_id, KalshiOrderStatus.RESTING, sleep)
    finally:
        # Always try to cancel, even if the status check failed.
        cancel = await client.cancel_order(created.order_id, market.ticker)
    canceled = await _wait_for_status(client, created.order_id, KalshiOrderStatus.CANCELED, sleep)

    return {
        "environment": "demo",
        "balance_cents": balance.balance,
        "market": market.ticker,
        "exchange_index": market.exchange_index,
        "order_id": created.order_id,
        "client_order_id": str(cid),
        "placed": {
            "side": request.side.value,
            "price": request.price.to_kalshi(),
            "count": request.count,
            "post_only": True,
        },
        "status_after_place": resting.status.value,
        "canceled_count": format(cancel.reduced_by, "f"),
        "status_after_cancel": canceled.status.value,
        "filled_count": format(canceled.fill_count_fp, "f"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--ticker", help="market to use (default: first suitable open market)")
    args = parser.parse_args(argv)
    configure_logging("demo-script", level="WARNING", json=False, stream=sys.stderr)

    async def run() -> dict[str, Any]:
        async with _client_for_demo(load_settings()) as client:
            return await place_and_cancel(client, ticker=args.ticker)

    try:
        summary = asyncio.run(run())
    except (DemoScriptError, KalshiError, FileNotFoundError) as exc:
        sys.stderr.write(f"FAILED: {exc}\n")
        return 1
    sys.stdout.write(json.dumps(summary, indent=2) + "\n")
    sys.stdout.write("OK: placed and canceled an order on the Kalshi demo exchange.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
