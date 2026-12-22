"""Command line: ``python -m ingester {run,sync,verify}``.

* ``run``: the service. Syncs the catalog, then streams until stopped.
* ``sync``: sync series, events and markets once, then exit (``make seed``).
* ``verify --minutes 60``: run the service for a while, comparing local books
  with REST snapshots, then print the match rate. Exits 1 on any persistent
  mismatch (or if nothing could be checked). This is WP1.1's acceptance test
  against the real demo exchange.

Reads the usual settings (``.env``): ``KALSHI_ENV``, ``KALSHI_KEY_ID``,
``KALSHI_PRIVATE_KEY_PATH``, ``DATABASE_URL``, ``REDIS_URL``, plus ``INGESTER_*``
(``INGESTER_KALSHI_*`` can point the ingester alone at production prices).
Market data is read-only: the ingester never places orders.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal
import sys
from collections.abc import Sequence
from datetime import UTC, datetime

from common.bus import DEFAULT_MAXLEN, RedisPublisher
from common.config import Settings, load_settings
from common.enums import Stream
from common.logs import configure_logging, get_logger
from ingester.catalog import sync_catalog
from ingester.config import IngesterSettings, load_ingester_settings
from ingester.service import Ingester
from ingester.store import PostgresStore
from kalshi_client.rest import KalshiRestClient

log = get_logger("ingester")


def _database_url(settings: Settings) -> str:
    if settings.database_url is None:
        raise SystemExit("DATABASE_URL is not set (see .env.example)")
    return settings.database_url.get_secret_value()


async def _sync(settings: Settings, config: IngesterSettings) -> int:
    store = PostgresStore.from_url(_database_url(settings), settings.kalshi_env)
    try:
        async with KalshiRestClient.from_settings(settings) as rest:
            catalog = await sync_catalog(rest, store, config.series, datetime.now(UTC))
    finally:
        await store.aclose()
    log.info("seed done", markets=len(catalog.markets), live=len(catalog.live_tickers()))
    return 0


async def _serve(settings: Settings, config: IngesterSettings, minutes: float | None) -> int:
    store = PostgresStore.from_url(_database_url(settings), settings.kalshi_env)
    maxlen = {**DEFAULT_MAXLEN, Stream.MD_BOOKS: config.book_stream_maxlen}
    publisher = RedisPublisher.from_url(str(settings.redis_url), maxlen=maxlen)
    async with KalshiRestClient.from_settings(settings) as rest:
        ingester = Ingester(
            config=config,
            mode=settings.mode,
            rest=rest,
            ws_factory=Ingester.ws_factory_for(settings),
            store=store,
            publisher=publisher,
        )
        if config.metrics_port:
            ingester.metrics.serve(config.metrics_port)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):  # Windows
                loop.add_signal_handler(sig, ingester.stop)
        if minutes is not None:
            loop.call_later(minutes * 60, ingester.stop)
        try:
            await ingester.run()
        finally:
            await store.aclose()
            await publisher.aclose()
    stats = ingester.check_stats
    log.info("ingester stopped", book_checks=stats.summary())
    if minutes is None:
        return 0
    print(stats.summary())  # noqa: T201 - the verify command's report
    for detail in stats.mismatches:
        print(f"  mismatch: {detail}")  # noqa: T201
    return 0 if stats.checked > 0 and stats.mismatch == 0 else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ingester", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="stream market data until stopped")
    commands.add_parser("sync", help="sync series, events and markets once")
    verify = commands.add_parser("verify", help="run, then report the book match rate")
    verify.add_argument("--minutes", type=float, default=60.0)
    args = parser.parse_args(argv)

    configure_logging("ingester")
    settings = load_settings()
    config = load_ingester_settings()
    settings = config.apply_to(settings)
    if args.command == "sync":
        return asyncio.run(_sync(settings, config))
    return asyncio.run(_serve(settings, config, args.minutes if args.command == "verify" else None))


if __name__ == "__main__":
    sys.exit(main())
