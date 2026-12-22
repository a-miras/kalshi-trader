"""NBM probabilistic station forecasts (the "NBP" bulletin).

The National Blend of Models mixes many weather models into one forecast. Its NBP
bulletin gives, for each station and day, the expected high, how uncertain it is, and
five percentiles. NOAA keeps every bulletin since 2020 in a public S3 bucket, without
a key. Each is one text file of about 35 MB with 9,000 stations, so
:class:`NbmArchive` reads only the part it needs.

NBM's daytime high is reported at 00 UTC and doesn't cover exactly the same hours as
Kalshi's weather day. The model learns the usual difference from history.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

__all__ = [
    "BASE_URL",
    "CYCLE_HOURS",
    "HighForecast",
    "NbmArchive",
    "NbmError",
    "NbmNotFound",
    "NbmReport",
    "latest_cycle",
    "parse_report",
]

BASE_URL = "https://noaa-nbm-grib2-pds.s3.amazonaws.com"
CYCLE_HOURS = (1, 7, 13, 19)
"""The runs used, in UTC. NBM has other hours too, but not in every year."""

_HEADER = re.compile(
    r"^ (?P<station>\S+) +NBM +(?P<version>V\S+)? *NBP GUIDANCE +"
    r"(?P<month>\d+)/(?P<day>\d+)/(?P<year>\d{4}) +(?P<hour>\d{2})00 UTC",
    re.MULTILINE,
)
_FIELDS = {
    "TXNMN": "mean",
    "TXNSD": "sd",
    "TXNP1": "p10",
    "TXNP2": "p25",
    "TXNP5": "p50",
    "TXNP7": "p75",
    "TXNP9": "p90",
}
_BLOCK = 8_000
"""More than one station's text."""
_WINDOW = 32_000
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})

Sleep = Callable[[float], Awaitable[None]]


class NbmError(Exception):
    """The archive failed, or a bulletin isn't in the expected format."""


class NbmNotFound(NbmError):
    """The bulletin isn't in the archive (yet), or doesn't list the station."""


@dataclass(frozen=True, slots=True)
class HighForecast:
    """NBM's forecast of one day's high, in whole degrees Fahrenheit."""

    day: date
    lead_hours: int
    """Hours from the run to the end of the daytime period (00 UTC)."""
    mean: int
    sd: int
    p10: int
    p25: int
    p50: int
    p75: int
    p90: int


@dataclass(frozen=True, slots=True)
class NbmReport:
    station: str
    cycle: datetime
    version: str
    """NBM's version if the bulletin names it, e.g. ``V4.2``, else empty."""
    published_at: datetime
    """When the file reached the archive. Nobody could use it before."""
    highs: tuple[HighForecast, ...]


def latest_cycle(now: datetime) -> datetime:
    """The newest run of :data:`CYCLE_HOURS` that has started by ``now``."""
    now = now.astimezone(UTC)
    start = now.replace(minute=0, second=0, microsecond=0)
    while start.hour not in CYCLE_HOURS:
        start -= timedelta(hours=1)
    return start


# --------------------------------------------------------------------- parsing


def parse_report(block: str, published_at: datetime) -> NbmReport:
    """Parse one station's block, starting at its header line."""
    header = _HEADER.match(block)
    if header is None:
        raise NbmError(f"not an NBP bulletin: {block[:60]!r}")
    year, month, day, hour = (int(header[k]) for k in ("year", "month", "day", "hour"))
    cycle = datetime(year, month, day, hour, tzinfo=UTC)
    rows: dict[str, str] = {}
    for line in block.split("\n")[1:]:
        if _HEADER.match(line):
            break
        rows.setdefault(line[1:6].strip(), line)
    missing = {"FHR", *_FIELDS} - rows.keys()
    if missing:
        raise NbmError(f"{header['station']}: no {', '.join(sorted(missing))} in the bulletin")

    highs = []
    # Columns are found by where each forecast hour ends, so a blank can't shift them.
    for column in re.finditer(r"\d+", rows["FHR"]):
        lead = int(column[0])
        valid = cycle + timedelta(hours=lead)
        if valid.hour != 0:
            continue  # a nighttime low
        values = {name: _cell(rows[key], column.end()) for key, name in _FIELDS.items()}
        complete = {k: v for k, v in values.items() if v is not None}
        if len(complete) == len(values):
            about = (valid - timedelta(days=1)).date()
            highs.append(HighForecast(day=about, lead_hours=lead, **complete))
    return NbmReport(
        station=header["station"],
        cycle=cycle,
        version=header["version"] or "",
        published_at=published_at,
        highs=tuple(highs),
    )


def _cell(line: str, end: int) -> int | None:
    text = line[max(end - 4, 6) : end].replace("|", " ").split()
    if not text or not re.fullmatch(r"-?\d+", text[-1]):
        return None
    value = int(text[-1])
    return value if -90 < value < 200 else None  # -99 and 999 mean missing


# --------------------------------------------------------------------- archive


@dataclass(frozen=True, slots=True)
class _Part:
    text: str
    start: int
    size: int
    """Of the whole file."""
    published_at: datetime


class NbmArchive:
    """Reads bulletins from NOAA's public S3 bucket. Use as an async context manager."""

    def __init__(
        self,
        *,
        base_url: str = BASE_URL,
        timeout: float = 30.0,
        attempts: int = 4,
        transport: httpx.AsyncBaseTransport | None = None,
        max_connections: int = 10,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._http = httpx.AsyncClient(
            base_url=base_url,
            timeout=timeout,
            transport=transport,
            limits=httpx.Limits(max_connections=max_connections),
        )
        self._attempts = attempts
        self._sleep = sleep
        self._offsets: dict[str, int] = {}
        """Where each station was last found. It rarely moves between files."""

    async def __aenter__(self) -> NbmArchive:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._http.aclose()

    async def fetch(self, cycle: datetime, station: str) -> NbmReport:
        """One station's forecast from the run at ``cycle``."""
        cycle = cycle.astimezone(UTC)
        path = f"/blend.{cycle:%Y%m%d}/{cycle:%H}/text/blend_nbptx.t{cycle:%H}z"
        block, published_at = await self._find(path, station)
        report = parse_report(block, published_at)
        if report.cycle != cycle or report.station != station:
            raise NbmError(f"{path}: found {report.station} at {report.cycle}")
        return report

    async def _find(self, path: str, station: str) -> tuple[str, datetime]:
        known = self._offsets.get(station)
        if known is not None:
            part = await self._read(path, max(known - _WINDOW // 2, 0), _WINDOW)
            block = await self._block(path, part, station)
            if block is not None:
                return block, part.published_at
        # Stations are in alphabetical order, apart from some near the end.
        low, high = 0, None
        while high is None or high - low > _BLOCK:
            middle = low if high is None else (low + high) // 2
            part = await self._read(path, middle, _WINDOW)
            high = part.size if high is None else high
            block = await self._block(path, part, station)
            if block is not None:
                return block, part.published_at
            names = [m["station"] for m in _HEADER.finditer(part.text)]
            if not names:
                break
            if station < names[0]:
                high = middle
            else:
                low = max(middle, low + 1)
                if middle == 0:
                    low = _BLOCK
        part = await self._read(path, 0, None)
        block = await self._block(path, part, station)
        if block is None:
            raise NbmNotFound(f"{path}: no station {station}")
        return block, part.published_at

    async def _block(self, path: str, part: _Part, station: str) -> str | None:
        match = re.search(rf"^ {re.escape(station)} +NBM ", part.text, re.MULTILINE)
        if match is None or (match.start() == 0 and part.start > 0):
            return None  # absent, or possibly the end of a longer line
        offset = part.start + match.start()
        self._offsets[station] = offset
        block = part.text[match.start() :]
        if len(block) < _BLOCK and part.start + len(part.text) < part.size:
            block = (await self._read(path, offset, _BLOCK)).text
        return block[:_BLOCK]

    async def _read(self, path: str, start: int, length: int | None) -> _Part:
        headers = {} if length is None else {"Range": f"bytes={start}-{start + length - 1}"}
        response = await self._get(path, headers)
        text = response.content.decode("ascii", "replace")
        size = len(text)
        if response.status_code == 206:
            size = int(response.headers["Content-Range"].rpartition("/")[2])
        elif length is not None:
            text = text[start : start + length]  # the server ignored the range
        published = parsedate_to_datetime(response.headers["Last-Modified"])
        return _Part(text, start, size, published.astimezone(UTC))

    async def _get(self, path: str, headers: dict[str, str]) -> httpx.Response:
        problem: Any = None
        for attempt in range(self._attempts):
            if attempt:
                await self._sleep(2.0 ** (attempt - 1))
            try:
                response = await self._http.get(path, headers=headers)
            except httpx.TransportError as exc:
                problem = repr(exc)
                continue
            if response.status_code in (200, 206):
                return response
            if response.status_code == 404:
                raise NbmNotFound(f"{path}: not in the archive")
            problem = f"HTTP {response.status_code}"
            if response.status_code not in _RETRY_STATUSES:
                break
        raise NbmError(f"{path}: {problem}")
