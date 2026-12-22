"""Command line: ``python -m engine {run,download,train,evaluate}``.

* ``run``: the service. Turns new forecasts into predictions, until stopped.
* ``download``: fetch past forecasts, temperatures and prices into ``--data``. The first
  time takes about a quarter of an hour. Later runs only add what is new.
* ``train``: fit the model to that data and write its parameters file.
* ``evaluate``: score the model on days it hasn't learned from, as Markdown tables.

``run`` reads ``MODE``, ``DATABASE_URL``, ``REDIS_URL`` and ``ENGINE_*``. The others need
no settings and no key.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from common.bus import RedisPublisher
from common.config import KALSHI_URLS, Settings, load_settings
from common.enums import KalshiEnv, Mode
from common.logs import configure_logging, get_logger
from engine.config import EngineSettings, load_engine_settings
from engine.evaluate import score_against_prices, score_forecasts
from engine.fit import WINDOW_DAYS, examples, fit
from engine.history import BracketRow, ForecastRow, HighRow, PriceRow, download, read_rows
from engine.report import forecast_table, price_table
from engine.service import EngineService
from engine.store import EngineStore
from engine.weather_model import Parameters, WeatherModel
from kalshi_client.rest import KalshiRestClient

log = get_logger("engine")

DATA = Path("data/weather")
PARAMETERS = Path(__file__).with_name("weather_v1.json")


async def _run(settings: Settings, config: EngineSettings) -> int:
    if settings.mode not in (Mode.PAPER, Mode.DEMO):
        raise SystemExit(f"MODE={settings.mode} is not supported yet; use paper or demo")
    if settings.database_url is None:
        raise SystemExit("DATABASE_URL is not set (see .env.example)")
    store = EngineStore.from_url(settings.database_url.get_secret_value(), settings.mode)
    publisher = RedisPublisher.from_url(str(settings.redis_url))
    try:
        service = EngineService(
            model=WeatherModel(Parameters.load()), store=store, publisher=publisher, config=config
        )
        if config.metrics_port:
            service.metrics.serve(config.metrics_port)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):  # Windows
                loop.add_signal_handler(sig, service.stop)
        log.info("engine started", mode=settings.mode.value, model_version=service.model.version)
        await service.run()
        return 0
    finally:
        await store.aclose()
        await publisher.aclose()


async def _download(folder: Path) -> int:
    # Prices and results of the real exchange. They are public: no key, so no trading.
    async with KalshiRestClient(KALSHI_URLS[KalshiEnv.PROD][0]) as rest:
        await download(folder, rest, datetime.now(UTC).date())
    return 0


def _load(folder: Path) -> tuple[list[ForecastRow], list[HighRow]]:
    forecasts = read_rows(folder / "forecasts.csv", ForecastRow)
    highs = read_rows(folder / "highs.csv", HighRow)
    if not forecasts or not highs:
        raise SystemExit(f"no data in {folder}: run `python -m engine download` first")
    return forecasts, highs


def _train(folder: Path, out: Path, version: str) -> int:
    data = examples(*_load(folder))
    last = max(e.day for e in data)
    parameters = fit([e for e in data if e.day > last - timedelta(days=WINDOW_DAYS)], version)
    out.write_text(parameters.model_dump_json(indent=2) + "\n", encoding="utf-8")
    print(f"{version}: learned from {parameters.trained_from} to {last}, saved in {out}")  # noqa: T201
    return 0


def _evaluate(folder: Path, first: date) -> int:
    forecasts, highs = _load(folder)
    data = examples(forecasts, highs)
    last = max(e.day for e in data)
    print(f"## Forecasts, {first} to {last}\n")  # noqa: T201
    print(forecast_table(score_forecasts(data, first, last)))  # noqa: T201
    brackets = read_rows(folder / "brackets.csv", BracketRow)
    prices = read_rows(folder / "prices.csv", PriceRow)
    scores = score_against_prices(data, forecasts, brackets, prices)
    print("\n## Against Kalshi's prices\n")  # noqa: T201
    print(price_table(scores))  # noqa: T201
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="engine", description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="publish predictions until stopped")
    for name, text in (
        ("download", "fetch past forecasts, temperatures and prices"),
        ("train", "fit the model and write its parameters file"),
        ("evaluate", "score the model on days it hasn't learned from"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("--data", type=Path, default=DATA)
        if name == "train":
            command.add_argument("--out", type=Path, default=PARAMETERS)
            command.add_argument("--version", required=True, help="a new version, e.g. 1.1.0")
        if name == "evaluate":
            command.add_argument("--first", type=date.fromisoformat, default=date(2026, 1, 1))
    args = parser.parse_args(argv)

    configure_logging("engine")
    if args.command == "download":
        return asyncio.run(_download(args.data))
    if args.command == "train":
        return _train(args.data, args.out, args.version)
    if args.command == "evaluate":
        return _evaluate(args.data, args.first)
    return asyncio.run(_run(load_settings(), load_engine_settings()))


if __name__ == "__main__":
    sys.exit(main())
