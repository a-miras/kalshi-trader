"""NWS signal providers: gridpoint forecasts, hourly forecasts and observations.

Each provider implements :class:`common.protocols.SignalProvider` for one NWS
product and every configured station. A fetch asks NWS for each station in
turn. One station failing doesn't stop the others: its error is kept in
:attr:`NwsProvider.errors` for the service to log and count.

Stored signals (``raw_signals``, ``provider = "nws"``, ``subject`` = station id):

* ``gridpoint_forecast``: the raw forecast grid (``/gridpoints/{office}/{x},{y}``)
  for the selected :data:`GRID_LAYERS`. Each layer keeps NWS's own values:
  ``{"valid_time": "2026-12-06T18:00:00+00:00/PT3H", "value": 5.6}``.
  ``valid_from``/``valid_to`` span the whole grid.
* ``hourly_forecast``: the hour-by-hour periods (``.../forecast/hourly``).
* ``observation``: one row per station reading (``/stations/{id}/observations``),
  ``valid_from = valid_to =`` the reading's timestamp. Quantities keep NWS's
  unit and quality-control flag.

``fetched_at`` is when the response arrived, so a backtest only sees data that
existed at its decision time. Forecasts carry NWS's ``update_time``. Deciding
what is new (and so worth storing) is the service's job, not the provider's;
:attr:`NwsProvider.keep_alive` tells it how often to store an unchanged forecast.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from common.events import RawSignal
from common.logs import get_logger
from signals.nws import (
    NwsError,
    NwsNotFound,
    Station,
    StationDirectory,
    parse_time,
    parse_valid_time,
)

__all__ = [
    "GRID_LAYERS",
    "OBSERVATION_FIELDS",
    "PROVIDER",
    "GridpointForecastProvider",
    "HourlyForecastProvider",
    "NwsProvider",
    "ObservationProvider",
]

log = get_logger(__name__)

PROVIDER = "nws"

GRID_LAYERS = (
    "temperature",
    "maxTemperature",
    "minTemperature",
    "dewpoint",
    "apparentTemperature",
    "relativeHumidity",
    "skyCover",
    "windSpeed",
    "windGust",
    "windDirection",
    "probabilityOfPrecipitation",
    "quantitativePrecipitation",
)
"""Gridpoint layers worth keeping for temperature models. Others are dropped to
keep rows small."""

OBSERVATION_FIELDS = (
    "temperature",
    "dewpoint",
    "maxTemperatureLast24Hours",
    "minTemperatureLast24Hours",
    "relativeHumidity",
    "windDirection",
    "windSpeed",
    "windGust",
    "barometricPressure",
    "seaLevelPressure",
    "visibility",
    "precipitationLastHour",
    "precipitationLast3Hours",
    "precipitationLast6Hours",
    "windChill",
    "heatIndex",
)
"""Quantitative observation fields, stored as ``{"unit", "value", "qc"}``."""

OBSERVATION_OVERLAP = timedelta(hours=1)
"""Observations are re-requested from a little before the newest one stored:
NWS fills in quality-controlled values up to about 20 minutes late."""

Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class NwsProvider:
    """Shared plumbing: one product, every station, per-station error isolation."""

    name: str = PROVIDER
    product: str
    """The ``raw_signals.name`` this provider writes."""
    keep_alive: timedelta | None = None
    """Store an unchanged signal again once the last copy is this old, so the table
    shows the data was still current (forecasts can go hours without an update)."""

    def __init__(
        self,
        directory: StationDirectory,
        stations: Sequence[str],
        schedule: str,
        *,
        clock: Clock = _utc_now,
    ) -> None:
        self.directory = directory
        self.stations = tuple(stations)
        self.schedule = schedule
        self._clock = clock
        self.errors: dict[str, str] = {}
        """Stations that failed in the last fetch, with the reason."""

    @property
    def job(self) -> str:
        return f"{self.name}.{self.product}"

    async def fetch(self, now: datetime) -> list[RawSignal]:
        self.errors = {}
        signals: list[RawSignal] = []
        for station_id in self.stations:
            try:
                station = await self.directory.get(station_id)
                signals.extend(await self._fetch_station(station, now))
            except NwsNotFound as exc:
                # A moved gridpoint 404s: look the station up again next time.
                self.directory.forget(station_id)
                self._failed(station_id, exc)
            except (NwsError, KeyError, TypeError, ValueError) as exc:
                self._failed(station_id, exc)
        return signals

    def saved(self, stored: Iterable[tuple[str, str, datetime]]) -> None:
        """Called with ``(name, subject, valid_from)`` of stored signals. Unused here."""
        return None

    def _failed(self, station_id: str, exc: Exception) -> None:
        reason = f"{type(exc).__name__}: {exc}"
        self.errors[station_id] = reason
        log.warning("nws fetch failed", job=self.job, station=station_id, error=reason)

    async def _fetch_station(self, station: Station, now: datetime) -> list[RawSignal]:
        raise NotImplementedError

    def _signal(
        self,
        station: Station,
        *,
        valid_from: datetime,
        valid_to: datetime | None,
        values: dict[str, Any],
    ) -> RawSignal:
        return RawSignal(
            signal_id=uuid4(),
            provider=self.name,
            name=self.product,
            subject=station.station_id,
            fetched_at=self._clock(),
            valid_from=valid_from,
            valid_to=valid_to,
            values=values,
        )


class GridpointForecastProvider(NwsProvider):
    """``/gridpoints/{office}/{x},{y}``: the raw forecast grid behind every NWS forecast."""

    product: str = "gridpoint_forecast"
    keep_alive: timedelta | None = timedelta(hours=3)

    async def _fetch_station(self, station: Station, now: datetime) -> list[RawSignal]:
        body = await self.directory.client.get_json(station.gridpoint_path)
        props = body["properties"]
        valid_from, valid_to = parse_valid_time(props["validTimes"])
        layers: dict[str, Any] = {}
        for key in GRID_LAYERS:
            layer = props.get(key)
            if not isinstance(layer, Mapping):
                continue
            layers[key] = {
                "uom": layer.get("uom"),
                "values": [
                    {"valid_time": str(v["validTime"]), "value": v.get("value")}
                    for v in layer.get("values", [])
                ],
            }
        values = {
            **station.describe(),
            "update_time": parse_time(props["updateTime"]).isoformat(),
            "elevation_m": _quantity(props.get("elevation")).get("value"),
            "layers": layers,
        }
        return [self._signal(station, valid_from=valid_from, valid_to=valid_to, values=values)]


class HourlyForecastProvider(NwsProvider):
    """``/gridpoints/{office}/{x},{y}/forecast/hourly``: the public hourly forecast."""

    product: str = "hourly_forecast"
    keep_alive: timedelta | None = timedelta(hours=3)

    async def _fetch_station(self, station: Station, now: datetime) -> list[RawSignal]:
        body = await self.directory.client.get_json(f"{station.gridpoint_path}/forecast/hourly")
        props = body["properties"]
        periods = [_period(p) for p in props["periods"]]
        if not periods:
            raise ValueError("hourly forecast has no periods")
        values = {
            **station.describe(),
            "update_time": parse_time(props["updateTime"]).isoformat(),
            "periods": periods,
        }
        return [
            self._signal(
                station,
                valid_from=parse_time(periods[0]["start"]),
                valid_to=parse_time(periods[-1]["end"]),
                values=values,
            )
        ]


class ObservationProvider(NwsProvider):
    """``/stations/{id}/observations``: what the station actually measured."""

    product: str = "observation"

    def __init__(
        self,
        directory: StationDirectory,
        stations: Sequence[str],
        schedule: str,
        *,
        lookback: timedelta = timedelta(hours=3),
        clock: Clock = _utc_now,
    ) -> None:
        super().__init__(directory, stations, schedule, clock=clock)
        self.lookback = lookback
        self.newest: dict[str, datetime] = {}
        """Newest stored observation per station; the next request starts near it."""

    def saved(self, stored: Iterable[tuple[str, str, datetime]]) -> None:
        """Tell the provider what is stored, as ``(name, subject, valid_from)``:
        at start-up from the database, then after every save."""
        for name, subject, valid_from in stored:
            if name != self.product:
                continue
            newest = self.newest.get(subject)
            if newest is None or valid_from > newest:
                self.newest[subject] = valid_from

    def _start(self, station_id: str, now: datetime) -> datetime:
        start = now - self.lookback
        newest = self.newest.get(station_id)
        if newest is not None:
            # Catch up after an outage (NWS keeps 7 days), with some overlap.
            start = min(start, newest - OBSERVATION_OVERLAP)
        return max(start, now - timedelta(days=7))

    async def _fetch_station(self, station: Station, now: datetime) -> list[RawSignal]:
        start = self._start(station.station_id, now)
        body = await self.directory.client.get_json(
            f"/stations/{station.station_id}/observations",
            params={"start": start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")},
        )
        signals = []
        for feature in body.get("features", []):
            props = feature.get("properties") or {}
            if not props.get("timestamp"):
                continue
            at = parse_time(props["timestamp"])
            values: dict[str, Any] = {
                "station_name": station.name,
                "time_zone": station.time_zone,
                "timestamp": at.isoformat(),
                "raw_message": props.get("rawMessage") or None,
                "text_description": props.get("textDescription") or None,
            }
            for key in OBSERVATION_FIELDS:
                if key in props:
                    values[key] = _quantity(props[key])
            signals.append(self._signal(station, valid_from=at, valid_to=at, values=values))
        signals.sort(key=lambda s: s.valid_from)
        return signals


def _quantity(raw: Any) -> dict[str, Any]:
    """An NWS QuantitativeValue as ``{"unit", "value", "qc"}`` (missing parts are None)."""
    if not isinstance(raw, Mapping):
        return {"unit": None, "value": None, "qc": None}
    return {
        "unit": raw.get("unitCode"),
        "value": raw.get("value"),
        "qc": raw.get("qualityControl"),
    }


def _period(raw: Mapping[str, Any]) -> dict[str, Any]:
    """One hourly period, with the fields a temperature model can use."""
    temperature = raw.get("temperature")
    unit = raw.get("temperatureUnit")
    if isinstance(temperature, Mapping):  # NWS's QuantitativeValue feature flag
        unit = temperature.get("unitCode")
        temperature = temperature.get("value")
    return {
        "start": parse_time(raw["startTime"]).isoformat(),
        "end": parse_time(raw["endTime"]).isoformat(),
        "is_daytime": raw.get("isDaytime"),
        "temperature": temperature,
        "temperature_unit": unit,
        "dewpoint": _quantity(raw.get("dewpoint")),
        "relative_humidity": _quantity(raw.get("relativeHumidity")),
        "probability_of_precipitation": _quantity(raw.get("probabilityOfPrecipitation")),
        "wind_speed": raw.get("windSpeed"),
        "wind_direction": raw.get("windDirection"),
        "short_forecast": raw.get("shortForecast"),
    }
