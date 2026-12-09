"""A small client for the National Weather Service API (``api.weather.gov``).

* Every request sends the ``User-Agent`` NWS requires (``NWS_USER_AGENT``) and
  asks for GeoJSON.
* Outages are common: 429, 5xx, timeouts and connection errors are retried with
  backoff (honouring ``Retry-After``). Other errors raise :class:`NwsError`
  straight away; 404 raises :class:`NwsNotFound`.
* :class:`StationDirectory` turns a station id into its coordinates, time zone
  and forecast gridpoint (``/stations/{id}`` then ``/points/{lat},{lon}``), and
  looks it up again after a while because NWS can move gridpoints.

The module also parses NWS time formats: ISO 8601 timestamps and the
``validTime`` intervals of gridpoint data (``2026-12-06T18:00:00+00:00/PT3H``).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from common.logs import get_logger

__all__ = [
    "NwsClient",
    "NwsError",
    "NwsNotFound",
    "Station",
    "StationDirectory",
    "parse_time",
    "parse_valid_time",
]

log = get_logger(__name__)

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_RETRY_DELAY = 30.0

Sleep = Callable[[float], Awaitable[None]]
Clock = Callable[[], datetime]


class NwsError(Exception):
    """The NWS API failed (after retries, for retryable errors)."""


class NwsNotFound(NwsError):
    """404: the station, point or gridpoint doesn't exist (or no longer does)."""


class NwsClient:
    """GET JSON from ``api.weather.gov`` with retries. Use as an async context manager."""

    def __init__(
        self,
        user_agent: str,
        *,
        base_url: str = "https://api.weather.gov",
        timeout: float = 30.0,
        attempts: int = 4,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        if not user_agent.strip():
            raise ValueError("NWS requires a User-Agent (set NWS_USER_AGENT)")
        if attempts < 1:
            raise ValueError("attempts must be at least 1")
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"User-Agent": user_agent, "Accept": "application/geo+json"},
            timeout=timeout,
            follow_redirects=True,  # /points redirects to 4-decimal coordinates
            transport=transport,
        )
        self._attempts = attempts
        self._sleep = sleep
        self.requests = 0
        """Requests sent, retries included."""

    async def __aenter__(self) -> NwsClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def get_json(self, path: str, params: Mapping[str, str] | None = None) -> dict[str, Any]:
        """GET ``path`` and return the decoded JSON object."""
        last = ""
        delay = 1.0
        for attempt in range(self._attempts):
            if attempt:
                await self._sleep(delay)
                delay = min(delay * 2, MAX_RETRY_DELAY)
            self.requests += 1
            try:
                response = await self._http.get(path, params=params)
            except httpx.TransportError as exc:  # includes timeouts
                last = f"{type(exc).__name__}: {exc}"
                log.warning("nws request failed", path=path, attempt=attempt + 1, error=last)
                continue
            if response.status_code in RETRY_STATUSES:
                last = f"HTTP {response.status_code}"
                delay = _retry_after(response, delay)
                log.warning("nws request failed", path=path, attempt=attempt + 1, error=last)
                continue
            if response.status_code == 404:
                raise NwsNotFound(f"{path}: not found")
            if response.status_code >= 400:
                raise NwsError(f"{path}: HTTP {response.status_code}: {_detail(response)}")
            try:
                body = response.json()
            except ValueError as exc:
                raise NwsError(f"{path}: response is not JSON") from exc
            if not isinstance(body, dict):
                raise NwsError(f"{path}: expected a JSON object")
            return body
        raise NwsError(f"{path}: gave up after {self._attempts} attempts ({last})")


def _retry_after(response: httpx.Response, default: float) -> float:
    value = response.headers.get("Retry-After", "")
    try:
        return min(max(float(value), 0.0), MAX_RETRY_DELAY)
    except ValueError:
        return default


def _detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(body, dict):
        return str(body.get("detail") or body.get("title") or "")[:200]
    return ""


# --------------------------------------------------------------------- stations


@dataclass(frozen=True, slots=True)
class Station:
    """An observation station and the forecast gridpoint that covers it."""

    station_id: str
    name: str
    latitude: float
    longitude: float
    time_zone: str
    office: str
    """Forecast office (``gridId``), e.g. ``OKX``."""
    grid_x: int
    grid_y: int

    @property
    def gridpoint_path(self) -> str:
        return f"/gridpoints/{self.office}/{self.grid_x},{self.grid_y}"

    def describe(self) -> dict[str, Any]:
        """The station fields stored with each signal."""
        return {
            "station_name": self.name,
            "latitude": self.latitude,
            "longitude": self.longitude,
            "time_zone": self.time_zone,
            "office": self.office,
            "grid_x": self.grid_x,
            "grid_y": self.grid_y,
        }


class StationDirectory:
    """Looks stations up once and caches them for ``refresh``."""

    def __init__(
        self,
        client: NwsClient,
        *,
        refresh: timedelta = timedelta(hours=24),
        clock: Clock = lambda: datetime.now(UTC),
    ) -> None:
        self._client = client
        self._refresh = refresh
        self._clock = clock
        self._cache: dict[str, tuple[Station, datetime]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    @property
    def client(self) -> NwsClient:
        return self._client

    async def get(self, station_id: str) -> Station:
        # One lookup at a time per station: providers starting together share it.
        async with self._locks.setdefault(station_id, asyncio.Lock()):
            cached = self._cache.get(station_id)
            if cached is not None and self._clock() - cached[1] < self._refresh:
                return cached[0]
            station = await self._lookup(station_id)
            self._cache[station_id] = (station, self._clock())
            return station

    def forget(self, station_id: str) -> None:
        """Look the station up again next time (for example after a gridpoint 404)."""
        self._cache.pop(station_id, None)

    async def _lookup(self, station_id: str) -> Station:
        body = await self._client.get_json(f"/stations/{station_id}")
        try:
            longitude, latitude = (float(c) for c in body["geometry"]["coordinates"][:2])
            props = body["properties"]
            name = str(props.get("name") or station_id)
            time_zone = str(props["timeZone"])
        except (KeyError, TypeError, ValueError) as exc:
            raise NwsError(f"station {station_id}: unexpected response ({exc!r})") from exc
        point = await self._client.get_json(f"/points/{latitude:.4f},{longitude:.4f}")
        try:
            pprops = point["properties"]
            office = str(pprops["gridId"])
            grid_x = int(pprops["gridX"])
            grid_y = int(pprops["gridY"])
        except (KeyError, TypeError, ValueError) as exc:
            raise NwsError(f"point for {station_id}: unexpected response ({exc!r})") from exc
        station = Station(station_id, name, latitude, longitude, time_zone, office, grid_x, grid_y)
        log.info("nws station resolved", station=station_id, gridpoint=station.gridpoint_path)
        return station


# --------------------------------------------------------------------- time formats

_DURATION = re.compile(
    r"^P(?:(?P<weeks>\d+)W)?(?:(?P<days>\d+)D)?"
    r"(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$"
)


def parse_time(value: str) -> datetime:
    """An NWS ISO 8601 timestamp, as an aware UTC datetime."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp without a time zone: {value!r}")
    return parsed.astimezone(UTC)


def _parse_duration(value: str) -> timedelta:
    match = _DURATION.match(value)
    if match is None or value in ("P", "PT") or value.endswith("T"):
        raise ValueError(f"not an ISO 8601 duration: {value!r}")
    parts = {k: int(v) for k, v in match.groupdict().items() if v is not None}
    return timedelta(**parts)


def parse_valid_time(value: str) -> tuple[datetime, datetime]:
    """A ``validTime`` interval: ``start/duration`` or ``start/end``, as UTC datetimes."""
    start_text, sep, rest = value.partition("/")
    if not sep or not rest:
        raise ValueError(f"not an ISO 8601 interval: {value!r}")
    start = parse_time(start_text)
    end = start + _parse_duration(rest) if rest.startswith("P") else parse_time(rest)
    if end < start:
        raise ValueError(f"interval ends before it starts: {value!r}")
    return start, end
