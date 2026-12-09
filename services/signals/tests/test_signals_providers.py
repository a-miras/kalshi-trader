"""NWS providers against the fake NWS API."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from tests.fake_nws import (
    STATIONS,
    FakeNws,
    gridpoint_properties,
    hourly_properties,
    observation_properties,
)

from common.events import RawSignal
from common.protocols import SignalProvider
from signals.nws import NwsClient, StationDirectory
from signals.providers import (
    GridpointForecastProvider,
    HourlyForecastProvider,
    NwsProvider,
    ObservationProvider,
)

NOW = datetime(2026, 12, 6, 18, 7, tzinfo=UTC)
NYC = STATIONS["KNYC"].gridpoint
CHI = STATIONS["KMDW"].gridpoint


def _fetch(
    fake: FakeNws,
    build: Callable[[StationDirectory], NwsProvider],
    now: datetime = NOW,
) -> tuple[NwsProvider, list[RawSignal]]:
    async def scenario() -> tuple[NwsProvider, list[RawSignal]]:
        client: NwsClient
        async with fake.client() as client:
            provider = build(StationDirectory(client, clock=lambda: now))
            return provider, await provider.fetch(now)

    return asyncio.run(scenario())


def test_providers_satisfy_the_plugin_interface() -> None:
    async def scenario() -> None:
        async with FakeNws().client() as client:
            directory = StationDirectory(client)
            for cls in (GridpointForecastProvider, HourlyForecastProvider, ObservationProvider):
                provider = cls(directory, ["KNYC"], "*/30 * * * *")
                assert isinstance(provider, SignalProvider)
                assert provider.name == "nws"
                assert provider.job == f"nws.{provider.product}"

    asyncio.run(scenario())


def test_gridpoint_forecast_keeps_selected_layers_and_both_times() -> None:
    fake = FakeNws()
    start = datetime(2026, 12, 6, 17, 0, tzinfo=UTC)
    fake.gridpoints[NYC] = gridpoint_properties(NOW - timedelta(minutes=20), start)
    _, signals = _fetch(
        fake, lambda d: GridpointForecastProvider(d, ["KNYC"], "*/30 * * * *", clock=lambda: NOW)
    )
    [signal] = signals
    assert (signal.provider, signal.name, signal.subject) == ("nws", "gridpoint_forecast", "KNYC")
    assert signal.fetched_at == NOW
    assert (signal.valid_from, signal.valid_to) == (start, start + timedelta(hours=6))
    values = signal.values
    assert values["update_time"] == (NOW - timedelta(minutes=20)).isoformat()
    assert values["office"] == "OKX" and values["grid_x"] == 33
    assert values["time_zone"] == "America/New_York"
    assert set(values["layers"]) == {"temperature", "maxTemperature", "minTemperature"}  # type: ignore[arg-type]
    temperature = values["layers"]["temperature"]  # type: ignore[index,call-overload]
    assert temperature["uom"] == "wmoUnit:degC"  # type: ignore[index,call-overload]
    assert temperature["values"][0] == {  # type: ignore[index,call-overload]
        "valid_time": "2026-12-06T17:00:00+00:00/PT1H",
        "value": 5.0,
    }


def test_hourly_forecast_periods() -> None:
    fake = FakeNws()
    start = datetime(2026, 12, 6, 18, 0, tzinfo=UTC)
    fake.hourly[NYC] = hourly_properties(NOW - timedelta(hours=1), start, hours=3)
    _, [signal] = _fetch(fake, lambda d: HourlyForecastProvider(d, ["KNYC"], "*/30 * * * *"))
    assert signal.name == "hourly_forecast"
    assert (signal.valid_from, signal.valid_to) == (start, start + timedelta(hours=3))
    periods = signal.values["periods"]
    assert isinstance(periods, list) and len(periods) == 3
    assert periods[0]["temperature"] == 41  # type: ignore[index,call-overload]
    assert periods[0]["temperature_unit"] == "F"  # type: ignore[index,call-overload]
    assert periods[0]["probability_of_precipitation"]["value"] == 10  # type: ignore[index,call-overload]


def test_observations_one_signal_per_reading_oldest_first() -> None:
    fake = FakeNws()
    readings = [NOW - timedelta(minutes=m) for m in (7, 67, 127, 400)]
    fake.observations["KNYC"] = [observation_properties("KNYC", at) for at in readings]
    provider, signals = _fetch(
        fake,
        lambda d: ObservationProvider(d, ["KNYC"], "*/10 * * * *", lookback=timedelta(hours=3)),
    )
    assert [s.valid_from for s in signals] == sorted(
        readings[:3]
    )  # 400 min is outside the lookback
    first = signals[-1]
    assert first.valid_to == first.valid_from
    assert first.values["temperature"] == {"unit": "wmoUnit:degC", "value": 5.6, "qc": "V"}
    assert first.values["maxTemperatureLast24Hours"] == {
        "unit": "wmoUnit:degC",
        "value": None,
        "qc": None,
    }
    assert str(first.values["raw_message"]).startswith("KNYC ")
    [request] = [r for r in fake.requests if r.url.path.endswith("/observations")]
    assert request.url.params["start"] == "2026-12-06T15:07:00Z"
    assert isinstance(provider, ObservationProvider)


def test_observations_catch_up_from_the_newest_stored_reading() -> None:
    fake = FakeNws()
    fake.observations["KNYC"] = []

    def build(d: StationDirectory) -> NwsProvider:
        provider = ObservationProvider(d, ["KNYC"], "*/10 * * * *", lookback=timedelta(hours=3))
        provider.saved([("observation", "KNYC", NOW - timedelta(hours=10))])
        provider.saved([("hourly_forecast", "KNYC", NOW)])  # other products are ignored
        return provider

    _fetch(fake, build)
    [request] = [r for r in fake.requests if r.url.path.endswith("/observations")]
    assert request.url.params["start"] == "2026-12-06T07:07:00Z"  # newest - 1 hour


def test_catch_up_never_reaches_past_seven_days() -> None:
    fake = FakeNws()

    def build(d: StationDirectory) -> NwsProvider:
        provider = ObservationProvider(d, ["KNYC"], "*/10 * * * *")
        provider.saved([("observation", "KNYC", NOW - timedelta(days=30))])
        return provider

    _fetch(fake, build)
    [request] = [r for r in fake.requests if r.url.path.endswith("/observations")]
    assert request.url.params["start"] == "2026-11-29T18:07:00Z"


def test_one_failing_station_does_not_stop_the_others() -> None:
    fake = FakeNws()
    start = datetime(2026, 12, 6, 17, 0, tzinfo=UTC)
    fake.gridpoints[CHI] = gridpoint_properties(NOW, start)
    fake.fail(NYC, 500, 500, 500, 500)
    provider, signals = _fetch(
        fake, lambda d: GridpointForecastProvider(d, ["KNYC", "KMDW", "KXXX"], "*/30 * * * *")
    )
    assert [s.subject for s in signals] == ["KMDW"]
    assert set(provider.errors) == {"KNYC", "KXXX"}
    assert "gave up" in provider.errors["KNYC"]


def test_a_missing_gridpoint_triggers_a_fresh_station_lookup() -> None:
    fake = FakeNws()  # no gridpoint data: /gridpoints/OKX/33,37 is a 404

    async def scenario() -> None:
        async with fake.client() as client:
            provider = GridpointForecastProvider(StationDirectory(client), ["KNYC"], "* * * * *")
            assert await provider.fetch(NOW) == []
            assert "NwsNotFound" in provider.errors["KNYC"]
            await provider.fetch(NOW)

    asyncio.run(scenario())
    assert [p for p in fake.paths() if p.startswith("/stations/KNYC")] == ["/stations/KNYC"] * 2


def test_malformed_data_is_a_station_error_not_a_crash() -> None:
    fake = FakeNws()
    fake.gridpoints[NYC] = {"updateTime": "not a time", "validTimes": "nope"}
    provider, signals = _fetch(fake, lambda d: GridpointForecastProvider(d, ["KNYC"], "* * * * *"))
    assert signals == []
    assert "ValueError" in provider.errors["KNYC"]
