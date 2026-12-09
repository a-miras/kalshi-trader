"""NWS client: retries, errors, station lookup and time formats."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from tests.fake_nws import FakeNws

from signals.nws import (
    NwsClient,
    NwsError,
    NwsNotFound,
    StationDirectory,
    parse_time,
    parse_valid_time,
)

T0 = datetime(2026, 12, 6, 18, 0, tzinfo=UTC)


def test_parse_valid_time_with_durations() -> None:
    assert parse_valid_time("2026-12-06T18:00:00+00:00/PT1H") == (T0, T0 + timedelta(hours=1))
    assert parse_valid_time("2026-12-06T18:00:00+00:00/P7DT6H") == (
        T0,
        T0 + timedelta(days=7, hours=6),
    )
    assert parse_valid_time("2026-12-06T13:00:00-05:00/PT30M") == (
        T0,
        T0 + timedelta(minutes=30),
    )
    assert parse_valid_time("2026-12-06T18:00:00+00:00/2026-12-06T21:00:00+00:00")[1] == (
        T0 + timedelta(hours=3)
    )


@pytest.mark.parametrize(
    "value",
    [
        "2026-12-06T18:00:00+00:00",
        "2026-12-06T18:00:00+00:00/",
        "2026-12-06T18:00:00+00:00/P",
        "2026-12-06T18:00:00+00:00/PT",
        "2026-12-06T18:00:00+00:00/PT1X",
        "2026-12-06T18:00:00/PT1H",  # no time zone
        "2026-12-06T18:00:00+00:00/2026-12-06T17:00:00+00:00",  # ends before it starts
    ],
)
def test_parse_valid_time_rejects_bad_input(value: str) -> None:
    with pytest.raises(ValueError):
        parse_valid_time(value)


def test_parse_time_converts_to_utc() -> None:
    assert parse_time("2026-12-06T13:00:00-05:00") == T0
    assert parse_time("2026-12-06T13:00:00-05:00").tzinfo is UTC


def test_user_agent_and_geojson_are_sent() -> None:
    fake = FakeNws()

    async def scenario() -> None:
        async with fake.client() as client:
            await client.get_json("/stations/KNYC")

    asyncio.run(scenario())
    request = fake.requests[0]
    assert request.headers["User-Agent"] == "kalshi-trader-tests (tests@example.org)"
    assert request.headers["Accept"] == "application/geo+json"


def test_an_empty_user_agent_is_refused() -> None:
    with pytest.raises(ValueError, match="User-Agent"):
        NwsClient("  ")


def test_outages_are_retried() -> None:
    fake = FakeNws()
    fake.fail("/stations/KNYC", 503, 0, 429)  # 0 = connection error
    sleeps: list[float] = []

    async def record(seconds: float) -> None:
        sleeps.append(seconds)

    async def scenario() -> None:
        async with fake.client(sleep=record) as client:
            body = await client.get_json("/stations/KNYC")
            assert body["properties"]["stationIdentifier"] == "KNYC"
            assert client.requests == 4

    asyncio.run(scenario())
    assert sleeps == [1.0, 2.0, 4.0]


def test_gives_up_after_the_last_attempt() -> None:
    fake = FakeNws()
    fake.fail("/stations/KNYC", 500, 500, 500)

    async def scenario() -> None:
        async with fake.client(attempts=3) as client:
            with pytest.raises(NwsError, match="gave up after 3 attempts"):
                await client.get_json("/stations/KNYC")

    asyncio.run(scenario())


def test_not_found_and_client_errors_are_not_retried() -> None:
    fake = FakeNws()
    fake.fail("/stations/KNYC", 400)

    async def scenario() -> None:
        async with fake.client() as client:
            with pytest.raises(NwsNotFound):
                await client.get_json("/stations/NOPE")
            with pytest.raises(NwsError, match="HTTP 400"):
                await client.get_json("/stations/KNYC")
            assert client.requests == 2

    asyncio.run(scenario())


def test_station_directory_resolves_and_caches() -> None:
    fake = FakeNws()
    now = [T0]

    async def scenario() -> None:
        async with fake.client() as client:
            directory = StationDirectory(client, refresh=timedelta(hours=24), clock=lambda: now[0])
            station = await directory.get("KNYC")
            assert station.gridpoint_path == "/gridpoints/OKX/33,37"
            assert station.time_zone == "America/New_York"
            await directory.get("KNYC")
            assert client.requests == 2  # /stations then /points, once
            now[0] = T0 + timedelta(hours=25)
            await directory.get("KNYC")
            assert client.requests == 4
            directory.forget("KNYC")
            await directory.get("KNYC")
            assert client.requests == 6

    asyncio.run(scenario())
    assert "/points/40.7790,-73.9693" in list(fake.paths())


def test_concurrent_lookups_of_one_station_share_a_request() -> None:
    fake = FakeNws()

    async def scenario() -> None:
        async with fake.client() as client:
            directory = StationDirectory(client)
            stations = await asyncio.gather(*(directory.get("KNYC") for _ in range(3)))
            assert len(set(stations)) == 1
            assert client.requests == 2

    asyncio.run(scenario())
