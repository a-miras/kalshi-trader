"""Command line: ``python -m execution {run,cancel-all,demo-check}``.

* ``run``: the service. Simulated orders in ``MODE=paper``, real orders on the demo
  exchange in ``MODE=demo``. It refuses ``MODE=live`` until WP2.6.
* ``cancel-all``: cancel every order now, whether or not the service is running.
* ``demo-check``: run one order through its whole life on the demo exchange.

Reads ``MODE``, ``KALSHI_*``, ``DATABASE_URL``, ``REDIS_URL``, ``RISK_MAX_BOOK_AGE``
and ``EXECUTION_*``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal
import sys
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime

from redis.asyncio import Redis

from common.bus import RedisPublisher
from common.config import Settings, load_settings
from common.enums import Mode
from common.logs import configure_logging, get_logger
from execution.config import ExecutionSettings, load_execution_settings
from execution.demo_check import main as demo_check
from execution.kalshi import KalshiVenue
from execution.manager import OrderManager
from execution.orders import Venue
from execution.paper import PaperExchange, PaperVenue
from execution.service import ExecutionService
from execution.store import ExecutionStore
from kalshi_client.rest import KalshiRestClient

log = get_logger("execution")


def _now() -> datetime:
    return datetime.now(UTC)


@contextlib.asynccontextmanager
async def _manager(
    settings: Settings, config: ExecutionSettings, paper: PaperExchange | None
) -> AsyncIterator[OrderManager]:
    if settings.database_url is None:
        raise SystemExit("DATABASE_URL is not set (see .env.example)")
    async with contextlib.AsyncExitStack() as stack:
        venue: Venue
        if paper is not None:
            venue = PaperVenue(paper, _now)
        else:
            client = await stack.enter_async_context(KalshiRestClient.from_settings(settings))
            venue = KalshiVenue(client, group_contracts_limit=config.group_contracts_limit)
        store = ExecutionStore.from_url(settings.database_url.get_secret_value(), settings.mode)
        stack.push_async_callback(store.aclose)
        yield OrderManager(store=store, venue=venue, config=config, clock=_now)


def _paper(settings: Settings) -> PaperExchange | None:
    if settings.mode is Mode.PAPER:
        return PaperExchange(settings.risk.max_book_age)
    return None


async def _run(settings: Settings, config: ExecutionSettings) -> int:
    if settings.mode not in (Mode.PAPER, Mode.DEMO):
        raise SystemExit(f"MODE={settings.mode} is not supported yet; use paper or demo")
    paper = _paper(settings)
    redis = Redis.from_url(str(settings.redis_url))
    try:
        async with _manager(settings, config, paper) as manager:
            if config.metrics_port:
                manager.metrics.serve(config.metrics_port)
            service = ExecutionService(
                manager=manager,
                redis=redis,
                publisher=RedisPublisher(redis),
                config=config,
                paper=paper,
            )
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                with contextlib.suppress(NotImplementedError):  # Windows
                    loop.add_signal_handler(sig, service.stop)
            log.info("execution service started", mode=settings.mode.value)
            await service.run()
        return 0
    finally:
        await redis.aclose()


async def _cancel_all(settings: Settings, config: ExecutionSettings) -> int:
    redis = Redis.from_url(str(settings.redis_url))
    try:
        async with _manager(settings, config, _paper(settings)) as manager:
            events = await manager.cancel_all("canceled from the command line")
        print(f"All {settings.mode.value} orders are canceled.")  # noqa: T201
        try:
            for event in events:
                await RedisPublisher(redis).publish(event)
        except Exception as exc:  # the database is the record
            log.error("cancels not published", error=repr(exc))
        return 0
    finally:
        await redis.aclose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="execution", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="place and follow orders until stopped")
    commands.add_parser("cancel-all", help="cancel every order now")
    check = commands.add_parser("demo-check", help="test one order's life on the demo exchange")
    check.add_argument("--ticker", help="market to use (default: a suitable open market)")
    args = parser.parse_args(argv)

    if args.command == "demo-check":
        return demo_check(args.ticker)
    configure_logging("execution")
    settings, config = load_settings(), load_execution_settings()
    if args.command == "cancel-all":
        return asyncio.run(_cancel_all(settings, config))
    return asyncio.run(_run(settings, config))


if __name__ == "__main__":
    sys.exit(main())
