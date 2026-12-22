"""Check our profit and loss math on the Kalshi DEMO account (WP1.7 acceptance test).

Run with ``make portfolio-check``. It only reads. The demo URL is hard-coded, and it
refuses to run unless ``KALSHI_ENV=demo``. It needs no database: it takes every fill
Kalshi lists for the account, works out positions, fees and payouts from them with
the same code as the service, and compares the answers with Kalshi's own.

The account needs at least one trade. ``make demo-check`` makes one, with demo money.
"""

from __future__ import annotations

import asyncio
import json
import sys
from decimal import Decimal
from typing import Any

from common.config import KALSHI_URLS, Settings, load_settings
from common.enums import KalshiEnv, Side
from common.logs import configure_logging
from common.money import Money
from kalshi_client.errors import KalshiError
from kalshi_client.rest import KalshiRestClient
from kalshi_client.signer import Signer
from portfolio.checks import check_positions, check_settlements, check_totals, trade_from_kalshi
from portfolio.ledger import Result, build

__all__ = ["CheckError", "main", "run_check"]

DEMO_REST_URL = KALSHI_URLS[KalshiEnv.DEMO][0]


class CheckError(Exception):
    """The figures differ, or something the user needs to fix."""


async def run_check(client: KalshiRestClient) -> dict[str, Any]:
    """Compare and summarize. Raises :class:`CheckError` if anything differs."""
    fills = [f async for f in client.iter_fills()]
    if not fills:
        raise CheckError("this demo account has no trades yet; run `make demo-check` first")
    positions = [p async for p in client.iter_positions()]
    settlements = [s async for s in client.iter_settlements()]
    unusual = {s.ticker for s in settlements if s.market_result not in ("yes", "no")}
    trades = [trade_from_kalshi(f) for f in fills if f.ticker not in unusual]
    results = {
        s.ticker: Result(Side(s.market_result), s.settled_time)
        for s in settlements
        if s.ticker not in unusual
    }
    ledgers = build(trades, results)
    # Kalshi moves old trades to an archive, and may still list what they led to.
    since = min((t.ts for t in trades), default=fills[0].created_time)
    assert since is not None
    problems = [
        *check_totals(trades, results, ledgers, {}),
        *check_positions(ledgers, positions),
        *check_settlements(ledgers, results, settlements, since),
    ]
    if problems:
        raise CheckError("\n  ".join([f"{len(problems)} differ:", *(p.text for p in problems)]))
    zero = Decimal(0)
    settled = [x for x in ledgers.values() if x.settled is not None]
    return {
        "trades": len(trades),
        "markets": len(ledgers),
        "still_open": sum(x.net != 0 for x in ledgers.values()),
        "settled": len(settled),
        "skipped_unusual_settlements": len(unusual),
        "fees": str(Money.quantize(sum((x.fees for x in ledgers.values()), zero))),
        "realized_before_fees": str(
            Money.quantize(sum((x.realized for x in ledgers.values()), zero))
        ),
    }


def _client(settings: Settings) -> KalshiRestClient:
    if settings.kalshi_env is not KalshiEnv.DEMO:
        raise CheckError(f"refusing to run: KALSHI_ENV={settings.kalshi_env}, needs demo")
    if not settings.kalshi_key_id or not settings.kalshi_private_key_path:
        raise CheckError(
            "set KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PATH for a demo key "
            "(see docs/runbooks/kalshi-demo-key.md)"
        )
    signer = Signer.from_file(settings.kalshi_key_id, settings.kalshi_private_key_path)
    return KalshiRestClient(DEMO_REST_URL, signer)  # demo URL hard-coded on purpose


def main() -> int:
    configure_logging("portfolio-check", level="WARNING", json=False, stream=sys.stderr)

    async def run() -> dict[str, Any]:
        async with _client(load_settings()) as client:
            return await run_check(client)

    try:
        summary = asyncio.run(run())
    except (CheckError, KalshiError, FileNotFoundError) as exc:
        sys.stderr.write(f"FAILED: {exc}\n")
        return 1
    sys.stdout.write(json.dumps(summary, indent=2) + "\n")
    sys.stdout.write("OK: our figures match Kalshi's records on the demo exchange.\n")
    return 0
