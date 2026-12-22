"""Command line: ``python -m portfolio {run,demo-check}``.

* ``run``: the service. Keeps positions, settlements and the account value up to date
  for ``MODE`` paper or demo. It refuses ``MODE=live`` until WP2.6.
* ``demo-check``: compare our math with Kalshi's records of the demo account. Reads only.

Reads ``MODE``, ``KALSHI_*``, ``INGESTER_KALSHI_ENV``, ``DATABASE_URL``, ``REDIS_URL``
and ``PORTFOLIO_*``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal
import sys
from collections.abc import Sequence

from redis.asyncio import Redis

from common.bus import RedisPublisher
from common.config import Settings, load_settings
from common.enums import Mode
from common.logs import configure_logging, get_logger
from kalshi_client.rest import KalshiRestClient
from portfolio.config import PortfolioSettings, load_portfolio_settings, price_source
from portfolio.demo_check import main as demo_check
from portfolio.service import PortfolioService
from portfolio.store import PortfolioStore
from portfolio.tracker import StartingCashError, Tracker

log = get_logger("portfolio")


async def _run(settings: Settings, config: PortfolioSettings) -> int:
    if settings.mode not in (Mode.PAPER, Mode.DEMO):
        raise SystemExit(f"MODE={settings.mode} is not supported yet; use paper or demo")
    if settings.database_url is None:
        raise SystemExit("DATABASE_URL is not set (see .env.example)")
    source = price_source(settings)
    async with contextlib.AsyncExitStack() as stack:
        # Market results are public, so this client needs no key.
        public = settings.model_copy(
            update={"kalshi_env": source, "kalshi_key_id": None, "kalshi_private_key_path": None}
        )
        results = await stack.enter_async_context(KalshiRestClient.from_settings(public))
        account = None
        if settings.mode is not Mode.PAPER:
            account = await stack.enter_async_context(KalshiRestClient.from_settings(settings))
        store = PortfolioStore.from_url(
            settings.database_url.get_secret_value(), settings.mode, source
        )
        stack.push_async_callback(store.aclose)
        redis = Redis.from_url(str(settings.redis_url))
        stack.push_async_callback(redis.aclose)
        tracker = Tracker(store=store, config=config, results=results, account=account)
        if config.metrics_port:
            tracker.metrics.serve(config.metrics_port)
        service = PortfolioService(
            tracker=tracker, redis=redis, publisher=RedisPublisher(redis), config=config
        )
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):  # Windows
                loop.add_signal_handler(sig, service.stop)
        log.info("portfolio service started", mode=settings.mode.value, results=source.value)
        try:
            await service.run()
        except StartingCashError as exc:
            raise SystemExit(str(exc)) from None
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="portfolio", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="keep positions and the account value up to date")
    commands.add_parser("demo-check", help="compare our math with the demo account's records")
    args = parser.parse_args(argv)

    if args.command == "demo-check":
        return demo_check()
    configure_logging("portfolio")
    return asyncio.run(_run(load_settings(), load_portfolio_settings()))


if __name__ == "__main__":
    sys.exit(main())
