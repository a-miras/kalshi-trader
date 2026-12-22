"""Command line: ``python -m signals {run,once,report}``.

* ``run``: the service. Fetches from every provider now, then on its schedule.
* ``once``: run every provider once, print what was stored, exit 1 if any
  station failed. A quick check that the sources answer and the database is ready.
* ``report --hours 48``: WP1.2's acceptance check. Prints one line per station
  and product and exits 1 unless every series has data without long gaps.

Reads ``NWS_USER_AGENT``, ``DATABASE_URL``, ``REDIS_URL`` and ``SIGNALS_*``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import re
import signal
import sys
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from common.bus import DEFAULT_MAXLEN, RedisPublisher
from common.config import Settings, load_settings
from common.enums import KalshiEnv, Stream
from common.logs import configure_logging, get_logger
from kalshi_client.rest import KalshiRestClient
from signals.config import SignalsSettings, load_signals_settings
from signals.nbm import FinalHighProvider, NbmForecastProvider
from signals.nws import NwsClient, StationDirectory
from signals.providers import (
    PROVIDER,
    GridpointForecastProvider,
    HourlyForecastProvider,
    NwsProvider,
    ObservationProvider,
)
from signals.report import coverage_report
from signals.service import RunResult, ScheduledProvider, SignalsService
from signals.store import PostgresSignalStore
from weather.nbm import NbmArchive

log = get_logger("signals")

PLACEHOLDER_CONTACT = "your-contact@example.com"
"""The contact in ``.env.example``: not a way to reach anyone."""
_EMAIL = re.compile(r"[^\s@()<>,;]+@[^\s@()<>,;]+\.[^\s@()<>,;]+")
_WEBSITE = re.compile(r"(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,}(?:/\S*)?", re.IGNORECASE)
PRODUCTS = tuple(
    p.product for p in (GridpointForecastProvider, HourlyForecastProvider, ObservationProvider)
)


def _database_url(settings: Settings) -> str:
    if settings.database_url is None:
        raise SystemExit("DATABASE_URL is not set (see .env.example)")
    return settings.database_url.get_secret_value()


def nws_providers(client: NwsClient, config: SignalsSettings) -> list[NwsProvider]:
    directory = StationDirectory(client, refresh=config.station_refresh)
    stations = config.stations
    return [
        GridpointForecastProvider(directory, stations, config.gridpoint_schedule),
        HourlyForecastProvider(directory, stations, config.hourly_schedule),
        ObservationProvider(
            directory,
            stations,
            config.observation_schedule,
            lookback=config.observation_lookback,
        ),
    ]


def build_providers(
    client: NwsClient, archive: NbmArchive, kalshi: KalshiRestClient, config: SignalsSettings
) -> list[ScheduledProvider]:
    """Every provider, for the configured stations and schedules."""
    return [
        *nws_providers(client, config),
        NbmForecastProvider(archive, config.stations, config.nbm_schedule),
        FinalHighProvider(kalshi, config.stations, config.final_high_schedule),
    ]


def has_contact(user_agent: str) -> bool:
    """True if the User-Agent includes an email address or a website, as NWS asks."""
    text = user_agent.replace(PLACEHOLDER_CONTACT, "")
    return bool(_EMAIL.search(text) or _WEBSITE.search(text))


def _client(settings: Settings, config: SignalsSettings) -> NwsClient:
    agent = settings.nws_user_agent
    if not has_contact(agent):
        log.warning(
            "NWS_USER_AGENT has no real contact; NWS asks for one "
            "(e.g. 'kalshi-trader (you@example.org)')"
        )
    return NwsClient(agent, base_url=config.nws_base_url, timeout=config.request_timeout)


async def _service(
    settings: Settings, config: SignalsSettings, *, once: bool, serve_metrics: bool
) -> int:
    store = PostgresSignalStore.from_url(_database_url(settings))
    maxlen = {**DEFAULT_MAXLEN, Stream.SIG_RAW: config.stream_maxlen}
    publisher = RedisPublisher.from_url(str(settings.redis_url), maxlen=maxlen)
    try:
        # Final highs come from the real exchange, whatever MODE is. They are public, so
        # this client has no key and can't trade.
        public = settings.model_copy(
            update={
                "kalshi_env": KalshiEnv.PROD,
                "kalshi_key_id": None,
                "kalshi_private_key_path": None,
            }
        )
        async with (
            _client(settings, config) as client,
            NbmArchive(timeout=config.request_timeout) as archive,
            KalshiRestClient.from_settings(public) as kalshi,
        ):
            service = SignalsService(
                providers=build_providers(client, archive, kalshi, config),
                store=store,
                publisher=publisher,
                mode=settings.mode,
                fetch_timeout=config.fetch_timeout,
                heartbeat_interval=config.heartbeat_interval,
            )
            if once:
                return await _once(service)
            if serve_metrics and config.metrics_port:
                service.metrics.serve(config.metrics_port)
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                with contextlib.suppress(NotImplementedError):  # Windows
                    loop.add_signal_handler(sig, service.stop)
            await service.run()
            return 0
    finally:
        await store.aclose()
        await publisher.aclose()


async def _once(service: SignalsService) -> int:
    await service.prime()
    failed = False
    for provider in service.providers:
        stored = await service.run_once(provider)
        state = service.state[provider.job]
        print(f"{provider.job}: {state.last_result} - stored {stored}")  # noqa: T201
        if state.detail:
            print(f"  {state.detail}")  # noqa: T201
        failed |= state.last_result is not RunResult.OK
    return 1 if failed else 0


async def _report(settings: Settings, config: SignalsSettings, hours: float) -> int:
    store = PostgresSignalStore.from_url(_database_url(settings))
    end = datetime.now(UTC)
    start = end - timedelta(hours=hours)
    try:
        keys = await store.recent(PROVIDER, start)
    finally:
        await store.aclose()
    report = coverage_report(
        keys,
        stations=config.stations,
        products=PRODUCTS,
        start=start,
        end=end,
    )
    for row in report.rows:
        print(row.line())  # noqa: T201
    print(report.summary())  # noqa: T201
    return 0 if report.ok else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="signals", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="fetch on schedule until stopped")
    commands.add_parser("once", help="run every provider once, then exit")
    report = commands.add_parser("report", help="check stored coverage")
    report.add_argument("--hours", type=float, default=48.0)
    args = parser.parse_args(argv)

    configure_logging("signals")
    settings = load_settings()
    config = load_signals_settings()
    if args.command == "report":
        return asyncio.run(_report(settings, config, args.hours))
    once = args.command == "once"
    return asyncio.run(_service(settings, config, once=once, serve_metrics=not once))


if __name__ == "__main__":
    sys.exit(main())
