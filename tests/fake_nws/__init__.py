"""A fake National Weather Service API (httpx.MockTransport): no network.

Answers ``/stations/{id}``, ``/points/{lat},{lon}``, ``/gridpoints/{office}/{x},{y}``,
``.../forecast/hourly`` and ``/stations/{id}/observations`` in the same shape as
``api.weather.gov``, records every request, and can inject failures:
``fail(path_prefix, 503, 500)`` makes the next matching requests answer with
those statuses (``0`` means a connection error).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from signals.nws import NwsClient

BASE = "https://api.weather.gov"
AGENT = "kalshi-trader-tests (tests@example.org)"


async def no_sleep(_: float) -> None:
    return None


@dataclass
class FakeStation:
    station_id: str
    name: str
    latitude: float
    longitude: float
    time_zone: str
    office: str
    grid_x: int
    grid_y: int

    @property
    def gridpoint(self) -> str:
        return f"/gridpoints/{self.office}/{self.grid_x},{self.grid_y}"


STATIONS = {
    "KNYC": FakeStation(
        "KNYC",
        "New York City, Central Park",
        40.77898,
        -73.96925,
        "America/New_York",
        "OKX",
        33,
        37,
    ),
    "KMDW": FakeStation(
        "KMDW", "Chicago Midway Airport", 41.78417, -87.75528, "America/Chicago", "LOT", 70, 70
    ),
}


def iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


def gridpoint_properties(update_time: datetime, start: datetime, hours: int = 6) -> dict[str, Any]:
    """A small gridpoint forecast: a few layers over ``hours`` from ``start``."""
    temps = [
        {"validTime": f"{iso(start + timedelta(hours=h))}/PT1H", "value": 5.0 + h}
        for h in range(hours)
    ]
    return {
        "updateTime": iso(update_time),
        "validTimes": f"{iso(start)}/PT{hours}H",
        "elevation": {"unitCode": "wmoUnit:m", "value": 39.9},
        "temperature": {"uom": "wmoUnit:degC", "values": temps},
        "maxTemperature": {
            "uom": "wmoUnit:degC",
            "values": [{"validTime": f"{iso(start)}/PT13H", "value": 11.1}],
        },
        "minTemperature": {"uom": "wmoUnit:degC", "values": []},
        "weather": {"values": [{"validTime": f"{iso(start)}/PT6H", "value": []}]},  # not kept
    }


def hourly_properties(update_time: datetime, start: datetime, hours: int = 3) -> dict[str, Any]:
    periods = []
    for h in range(hours):
        at = start + timedelta(hours=h)
        periods.append(
            {
                "number": h + 1,
                "startTime": at.astimezone(UTC).isoformat(),
                "endTime": (at + timedelta(hours=1)).isoformat(),
                "isDaytime": True,
                "temperature": 41 + h,
                "temperatureUnit": "F",
                "temperatureTrend": "",
                "probabilityOfPrecipitation": {"unitCode": "wmoUnit:percent", "value": 10},
                "dewpoint": {"unitCode": "wmoUnit:degC", "value": -1.1},
                "relativeHumidity": {"unitCode": "wmoUnit:percent", "value": 60},
                "windSpeed": "10 mph",
                "windDirection": "NW",
                "shortForecast": "Sunny",
            }
        )
    return {
        "updateTime": iso(update_time),
        "generatedAt": iso(datetime.now(UTC)),
        "periods": periods,
    }


def observation_properties(
    station_id: str, at: datetime, temperature: float | None = 5.6, qc: str = "V"
) -> dict[str, Any]:
    return {
        "stationId": station_id,
        "timestamp": iso(at),
        "rawMessage": f"{station_id} {at:%d%H%M}Z 31010KT 10SM CLR 06/M01 A3012",
        "textDescription": "Clear",
        "temperature": {"unitCode": "wmoUnit:degC", "value": temperature, "qualityControl": qc},
        "dewpoint": {"unitCode": "wmoUnit:degC", "value": -1.1, "qualityControl": "V"},
        "maxTemperatureLast24Hours": {"unitCode": "wmoUnit:degC", "value": None},
        "relativeHumidity": {"unitCode": "wmoUnit:percent", "value": 62.1, "qualityControl": "V"},
        "windSpeed": {"unitCode": "wmoUnit:km_h-1", "value": 18.5, "qualityControl": "V"},
    }


@dataclass
class FakeNws:
    """Holds the fake API's data; tests change it between fetches."""

    stations: dict[str, FakeStation] = field(default_factory=lambda: dict(STATIONS))
    gridpoints: dict[str, dict[str, Any]] = field(default_factory=dict)
    """Gridpoint path → properties."""
    hourly: dict[str, dict[str, Any]] = field(default_factory=dict)
    """Gridpoint path → hourly forecast properties."""
    observations: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    """Station id → observation properties (any order)."""
    requests: list[httpx.Request] = field(default_factory=list)
    _failures: list[tuple[str, int]] = field(default_factory=list)

    def fail(self, path_prefix: str, *statuses: int) -> None:
        """The next requests whose path starts with ``path_prefix`` get these statuses."""
        self._failures.extend((path_prefix, s) for s in statuses)

    def client(self, **kwargs: Any) -> NwsClient:
        kwargs.setdefault("sleep", no_sleep)
        return NwsClient(AGENT, base_url=BASE, transport=httpx.MockTransport(self.handle), **kwargs)

    def paths(self) -> Iterator[str]:
        return (r.url.path for r in self.requests)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        for i, (prefix, status) in enumerate(self._failures):
            if path.startswith(prefix):
                del self._failures[i]
                if status == 0:
                    raise httpx.ConnectError("connection refused", request=request)
                return httpx.Response(
                    status, json={"title": "Unexpected Problem", "status": status}
                )
        if request.headers.get("User-Agent") != AGENT:
            return httpx.Response(403, json={"title": "Forbidden"})
        parts = path.strip("/").split("/")
        if parts[0] == "stations" and len(parts) == 2:
            return self._station(parts[1])
        if parts[0] == "stations" and len(parts) == 3 and parts[2] == "observations":
            return self._observations(parts[1], request.url.params.get("start"))
        if parts[0] == "points" and len(parts) == 2:
            return self._point(parts[1])
        if parts[0] == "gridpoints":
            gridpoint = "/" + "/".join(parts[:3])
            if len(parts) == 3 and gridpoint in self.gridpoints:
                return _feature(self.gridpoints[gridpoint])
            if parts[3:] == ["forecast", "hourly"] and gridpoint in self.hourly:
                return _feature(self.hourly[gridpoint])
        return httpx.Response(404, json={"title": "Not Found", "status": 404})

    def _station(self, station_id: str) -> httpx.Response:
        station = self.stations.get(station_id)
        if station is None:
            return httpx.Response(404, json={"title": "Not Found"})
        return httpx.Response(
            200,
            json={
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [station.longitude, station.latitude]},
                "properties": {
                    "stationIdentifier": station.station_id,
                    "name": station.name,
                    "timeZone": station.time_zone,
                },
            },
        )

    def _point(self, coordinates: str) -> httpx.Response:
        lat, lon = (float(c) for c in coordinates.split(","))
        for station in self.stations.values():
            if abs(station.latitude - lat) < 1e-3 and abs(station.longitude - lon) < 1e-3:
                return _feature(
                    {"gridId": station.office, "gridX": station.grid_x, "gridY": station.grid_y}
                )
        return httpx.Response(404, json={"title": "Not Found"})

    def _observations(self, station_id: str, start: str | None) -> httpx.Response:
        if station_id not in self.stations:
            return httpx.Response(404, json={"title": "Not Found"})
        since = datetime.fromisoformat(start) if start else None
        found = [
            o
            for o in self.observations.get(station_id, [])
            if since is None or datetime.fromisoformat(o["timestamp"]) >= since
        ]
        found.sort(key=lambda o: o["timestamp"], reverse=True)  # NWS: newest first
        return httpx.Response(
            200,
            json={
                "type": "FeatureCollection",
                "features": [{"type": "Feature", "properties": o} for o in found],
            },
        )


def _feature(properties: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={"type": "Feature", "properties": properties})
