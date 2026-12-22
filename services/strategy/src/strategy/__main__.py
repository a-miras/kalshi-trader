"""Command line: ``python -m strategy run``.

Reads ``MODE``, ``DATABASE_URL``, ``REDIS_URL``, ``RISK_*`` (the shared margins)
and ``STRATEGY_*``.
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
from strategy.config import StrategySettings, load_strategy_settings
from strategy.fair_value import FairValueParams, FairValueStrategy
from strategy.runner import StrategyRunner
from strategy.service import StrategyService
from strategy.store import StrategyStore, Waits

log = get_logger("strategy")


async def _run(settings: Settings, config: StrategySettings) -> int:
    if settings.database_url is None:
        raise SystemExit("DATABASE_URL is not set (see .env.example)")
    params = FairValueParams.from_limits(
        settings.risk,
        take_edge=config.take_edge,
        exit_edge=config.exit_edge,
        model_weight=config.model_weight,
        allow_take=config.allow_take,
    )
    store = StrategyStore.from_url(
        settings.database_url.get_secret_value(),
        settings.mode,
        Waits(answer=config.answer, order=config.order, retry=config.retry),
    )
    redis = Redis.from_url(str(settings.redis_url))
    try:
        runner = StrategyRunner(
            strategies=lambda fees: [FairValueStrategy(fees, params)],
            store=store,
            max_book_age=settings.risk.max_book_age,
            max_state_age=config.max_state_age,
        )
        if config.metrics_port:
            runner.metrics.serve(config.metrics_port)
        service = StrategyService(
            runner=runner, redis=redis, publisher=RedisPublisher(redis), config=config
        )
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):  # Windows
                loop.add_signal_handler(sig, service.stop)
        log.info("strategy service started", mode=settings.mode.value)
        await service.run()
        return 0
    finally:
        await store.aclose()
        await redis.aclose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="strategy", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="decide on trades until stopped")
    parser.parse_args(argv)

    configure_logging("strategy")
    return asyncio.run(_run(load_settings(), load_strategy_settings()))


if __name__ == "__main__":
    sys.exit(main())
