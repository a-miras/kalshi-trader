"""Command line: ``python -m risk {run,kill}``.

* ``run``: the service. Judges intents and watches the loss limits.
* ``kill --reason "..."``: turn trading off for ``MODE`` now. Turning it back on
  is done from the dashboard, on purpose.

Reads ``MODE``, ``DATABASE_URL``, ``REDIS_URL``, ``RISK_*`` and ``RISKSVC_*``.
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
from common.logs import configure_logging, get_logger
from risk.config import RiskServiceSettings, load_risk_settings
from risk.service import RiskEngine, RiskService
from risk.store import RiskStore

log = get_logger("risk")


def _store(settings: Settings) -> RiskStore:
    if settings.database_url is None:
        raise SystemExit("DATABASE_URL is not set (see .env.example)")
    return RiskStore.from_url(settings.database_url.get_secret_value())


async def _run(settings: Settings, config: RiskServiceSettings) -> int:
    store = _store(settings)
    redis = Redis.from_url(str(settings.redis_url))
    try:
        engine = RiskEngine(store=store, limits=settings.risk, config=config, mode=settings.mode)
        if config.metrics_port:
            engine.metrics.serve(config.metrics_port)
        service = RiskService(
            engine=engine, redis=redis, publisher=RedisPublisher(redis), config=config
        )
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):  # Windows
                loop.add_signal_handler(sig, service.stop)
        log.info("risk engine started", mode=settings.mode.value)
        await service.run()
        return 0
    finally:
        await store.aclose()
        await redis.aclose()


async def _kill(settings: Settings, config: RiskServiceSettings, reason: str) -> int:
    store = _store(settings)
    redis = Redis.from_url(str(settings.redis_url))
    try:
        engine = RiskEngine(store=store, limits=settings.risk, config=config, mode=settings.mode)
        events = await engine.kill(reason)
        print(f"Trading is off for {settings.mode.value}. Resume it from the dashboard.")  # noqa: T201
        try:
            for event in events:
                await RedisPublisher(redis).publish(event)
        except Exception as exc:  # the database is the record; the alert is best effort
            log.error("kill switch alert not published", error=repr(exc))
        return 0
    finally:
        await store.aclose()
        await redis.aclose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="risk", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="judge intents until stopped")
    kill = commands.add_parser("kill", help="turn trading off now")
    kill.add_argument("--reason", default="stopped from the command line")
    args = parser.parse_args(argv)

    configure_logging("risk")
    settings = load_settings()
    config = load_risk_settings()
    if args.command == "kill":
        return asyncio.run(_kill(settings, config, args.reason))
    return asyncio.run(_run(settings, config))


if __name__ == "__main__":
    sys.exit(main())
