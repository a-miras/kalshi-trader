"""Downloads what the weather model learns from and is tested on.

Everything is public and needs no key:

* NBM forecasts from NOAA's archive, one row per city, run and day;
* official daily highs from NOAA's climate records (GHCN-Daily);
* settled Kalshi events: The Weather Company's final high, each bracket and its result;
* hourly Kalshi prices of those brackets.

Files are plain CSV in a data folder (ignored by git). A second download only adds what
is missing. ``published_at`` is when a forecast reached the archive, so a test never uses
one before it existed.
"""

from __future__ import annotations

import asyncio
import csv
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, fields
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from common.logs import get_logger
from kalshi_client.models import Market
from kalshi_client.rest import KalshiRestClient
from weather.cities import CITIES, City, event_day
from weather.highs import final_highs
from weather.nbm import CYCLE_HOURS, NbmArchive, NbmError, NbmNotFound

__all__ = ["BracketRow", "ForecastRow", "HighRow", "PriceRow", "download", "read_rows"]

log = get_logger(__name__)

GHCN_URL = "https://noaa-ghcn-pds.s3.amazonaws.com/csv/by_station"
FIRST_DAY = date(2022, 1, 1)
MAX_LEAD = 47
"""Forecasts further ahead than this are never used: the markets aren't open yet."""
CHUNK = 28


@dataclass(frozen=True, slots=True)
class ForecastRow:
    station: str
    cycle: datetime
    day: date
    lead_hours: int
    published_at: datetime
    version: str
    mean: int
    sd: int
    p10: int
    p25: int
    p50: int
    p75: int
    p90: int


@dataclass(frozen=True, slots=True)
class HighRow:
    station: str
    day: date
    high_f: int
    source: str
    """``ghcn`` or ``kalshi``."""


@dataclass(frozen=True, slots=True)
class BracketRow:
    ticker: str
    event_ticker: str
    station: str
    day: date
    strike_type: str
    floor_strike: Decimal | None
    cap_strike: Decimal | None
    won: bool


@dataclass(frozen=True, slots=True)
class PriceRow:
    ticker: str
    at: datetime
    yes_bid: Decimal
    yes_ask: Decimal


# --------------------------------------------------------------------- CSV


def _parse(kind: str, text: str) -> Any:
    if "None" in kind and not text:
        return None
    if kind == "datetime":
        return datetime.fromisoformat(text)
    if kind == "date":
        return date.fromisoformat(text)
    if kind == "int":
        return int(text)
    if kind == "bool":
        return text == "True"
    return Decimal(text) if kind.startswith("Decimal") else text


def read_rows[Row](path: Path, row: type[Row]) -> list[Row]:
    """Every row of a file written by :func:`download`, or none if it doesn't exist."""
    if not path.exists():
        return []
    kinds = {f.name: str(f.type) for f in fields(row)}  # type: ignore[arg-type]
    with path.open(newline="", encoding="utf-8") as file:
        return [row(**{k: _parse(kinds[k], v) for k, v in r.items()}) for r in csv.DictReader(file)]


def _write(path: Path, rows: Iterable[Any], row: type[Any], *, append: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not append or not path.exists()
    with path.open("a" if append else "w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, [f.name for f in fields(row)], lineterminator="\n")
        if new:
            writer.writeheader()
        writer.writerows(asdict(r) for r in rows)


# --------------------------------------------------------------------- downloads


async def _forecasts(folder: Path, first: date, last: date) -> None:
    path = folder / "forecasts.csv"
    done = {(r.station, r.cycle) for r in read_rows(path, ForecastRow)}
    cycles = [
        datetime(d.year, d.month, d.day, hour, tzinfo=UTC)
        for d in (first + timedelta(days=i) for i in range((last - first).days + 1))
        for hour in CYCLE_HOURS
    ]
    todo = [(c, city) for c in cycles for city in CITIES if (city.station, c) not in done]
    missing = 0

    async def one(archive: NbmArchive, cycle: datetime, city: City) -> list[ForecastRow]:
        nonlocal missing
        try:
            report = await archive.fetch(cycle, city.station)
        except NbmNotFound:
            missing += 1
            return []
        except NbmError as exc:
            log.warning("forecast skipped", station=city.station, cycle=str(cycle), error=str(exc))
            missing += 1
            return []
        return [
            ForecastRow(
                station=city.station,
                cycle=cycle,
                published_at=report.published_at,
                version=report.version,
                **asdict(high),
            )
            for high in report.highs
            if high.lead_hours <= MAX_LEAD
        ]

    async with NbmArchive(max_connections=CHUNK) as archive:
        for start in range(0, len(todo), CHUNK * 10):
            batch = todo[start : start + CHUNK * 10]
            found = await asyncio.gather(*(one(archive, c, city) for c, city in batch))
            _write(path, (r for rows in found for r in rows), ForecastRow, append=True)
    log.info("forecasts downloaded", asked=len(todo), missing=missing)


async def _climate_highs(first: date) -> list[HighRow]:
    rows = []
    async with httpx.AsyncClient(timeout=60) as http:
        for city in CITIES:
            response = await http.get(f"{GHCN_URL}/{city.ghcn}.csv")
            response.raise_for_status()
            for r in csv.DictReader(response.text.splitlines()):
                day = datetime.strptime(r["DATE"], "%Y%m%d").replace(tzinfo=UTC).date()
                if r["ELEMENT"] == "TMAX" and day >= first and not r["Q_FLAG"]:
                    # Stored in tenths of a degree Celsius; measured in whole Fahrenheit.
                    high = round(int(r["DATA_VALUE"]) * 9 / 50 + 32)
                    rows.append(HighRow(city.station, day, high, "ghcn"))
    return rows


async def _settled(rest: KalshiRestClient) -> list[Market]:
    markets = []
    for city in CITIES:
        async for market in rest.iter_markets(
            series_ticker=city.series, status="settled", limit=1000
        ):
            markets.append(market)
    return markets


def _brackets(markets: Sequence[Market]) -> list[BracketRow]:
    by_series = {c.series: c for c in CITIES}
    rows = []
    for m in markets:
        day = event_day(m.event_ticker)
        raw = m.raw()
        if day is None or m.result not in ("yes", "no"):
            continue
        rows.append(
            BracketRow(
                ticker=m.ticker,
                event_ticker=m.event_ticker,
                station=by_series[m.event_ticker.partition("-")[0]].station,
                day=day,
                strike_type=str(raw.get("strike_type")),
                floor_strike=_decimal(raw.get("floor_strike")),
                cap_strike=_decimal(raw.get("cap_strike")),
                won=m.result == "yes",
            )
        )
    return rows


def _decimal(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


async def _prices(folder: Path, brackets: Sequence[BracketRow], rest_url: str) -> None:
    """Hourly bids and asks from the day before to the end of the day itself."""
    path = folder / "prices.csv"
    done = {r.ticker for r in read_rows(path, PriceRow)}
    days: dict[date, list[str]] = {}
    for b in brackets:
        if b.ticker not in done:
            days.setdefault(b.day, []).append(b.ticker)
    async with httpx.AsyncClient(timeout=30) as http:
        for day, tickers in sorted(days.items()):
            start = datetime(day.year, day.month, day.day, tzinfo=UTC) - timedelta(hours=9)
            params = {
                "market_tickers": ",".join(tickers),
                "start_ts": str(int(start.timestamp())),
                "end_ts": str(int((start + timedelta(hours=25)).timestamp())),
                "period_interval": "60",
            }
            rows = []
            for market in (await _candles(http, rest_url, params))["markets"]:
                for c in market["candlesticks"]:
                    bid, ask = c["yes_bid"].get("close_dollars"), c["yes_ask"].get("close_dollars")
                    if bid and ask:
                        at = datetime.fromtimestamp(c["end_period_ts"], UTC)
                        rows.append(
                            PriceRow(market["market_ticker"], at, Decimal(bid), Decimal(ask))
                        )
            _write(path, rows, PriceRow, append=True)


async def _candles(http: httpx.AsyncClient, rest_url: str, params: dict[str, str]) -> Any:
    for attempt in range(30):
        response = await http.get(f"{rest_url}/markets/candlesticks", params=params)
        if response.status_code != 429:
            response.raise_for_status()
            return response.json()
        await asyncio.sleep(min(1 + attempt, 10))
    raise RuntimeError("Kalshi kept answering 429 (too many requests)")


async def download(folder: Path, rest: KalshiRestClient, last: date) -> None:
    """Fetch everything up to ``last`` into ``folder``."""
    await _forecasts(folder, FIRST_DAY, last)
    markets = await _settled(rest)
    known = {b.ticker: b for b in read_rows(folder / "brackets.csv", BracketRow)}
    known.update((b.ticker, b) for b in _brackets(markets))
    _write(folder / "brackets.csv", known.values(), BracketRow)

    settled = [HighRow(h.city.station, h.day, h.high_f, "kalshi") for h in final_highs(markets)]
    old = [r for r in read_rows(folder / "highs.csv", HighRow) if r.source == "kalshi"]
    kalshi = {(r.station, r.day): r for r in [*old, *settled]}
    highs = [*await _climate_highs(FIRST_DAY), *kalshi.values()]
    _write(folder / "highs.csv", highs, HighRow)
    await _prices(folder, list(known.values()), rest.base_url)
    log.info("history downloaded", folder=str(folder), highs=len(highs), brackets=len(known))
