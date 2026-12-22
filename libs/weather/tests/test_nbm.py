"""NBM bulletins: parsing real text, and finding one station in a large file."""

import asyncio
from datetime import UTC, date, datetime

import pytest
from tests.fake_nbm import FakeNbm

from weather.nbm import NbmError, NbmNotFound, latest_cycle, parse_report

PUBLISHED = datetime(2024, 7, 5, 20, 3, tzinfo=UTC)
CYCLE = datetime(2026, 12, 22, 19, tzinfo=UTC)

# Copied from NOAA's archive. In the first the low comes first, in the second the high.
JULY = """\
 KNYC    NBM V4.2 NBP GUIDANCE    7/05/2024  1900 UTC
   SAT  06| SUN 07| MON 08| TUE 09| WED 10| THU 11| FRI 12| SAT 13| SUN 14|
 UTC    12| 00  12| 00  12| 00  12| 00  12| 00  12| 00  12| 00  12| 00  12| 00
 FHR    17| 29  41| 53  65| 77  89|101 113|125 137|149 161|173 185|197 209|221
 TXNMN  75| 89  76| 90  75| 89  75| 87  75| 87  75| 86  74| 84  73| 86  73| 89
 TXNSD   1|  4   2|  3   2|  3   1|  3   2|  4   2|  5   3|  5   3|  5   3|  5
 TXNP1  73| 84  73| 85  72| 84  73| 83  73| 82  72| 80  70| 77  69| 79  69| 84
 TXNP2  74| 87  74| 88  73| 88  74| 86  74| 85  73| 83  72| 80  71| 83  72| 86
 TXNP5  75| 89  76| 91  75| 90  75| 88  75| 88  75| 86  74| 85  73| 86  74| 90
 TXNP7  76| 91  78| 93  77| 91  76| 90  76| 91  76| 90  76| 88  75| 89  75| 94
 TXNP9  77| 93  79| 94  78| 93  77| 91  78| 93  78| 92  77| 90  76| 92  77| 95
"""
DECEMBER = """\
 KNYC    NBM  NBP GUIDANCE    12/22/2026  0700 UTC
        WED 23| THU 24| FRI 25| SAT 26| SUN 27| MON 28| TUE 29| WED 30| THU 31
 UTC    00  12| 00  12| 00  12| 00  12| 00  12| 00  12| 00  12| 00  12| 00  12
 FHR    17  29| 41  53| 65  77| 89 101|113 125|137 149|161 173|185 197|209 221
 TXNMN  48  41| 62  60| 65  41| 44  36| 48  40| 51  42| 49  39| 47  37| 45  37
 TXNSD   1   1|  1   4|  1   4|  3   3|  3   3|  4   5|  5   5|  5   5|  4   5
 TXNP1  46  39| 60  56| 63  37| 40  33| 44  37| 46  36| 42  33| 41  32| 39  32
 TXNP2  47  40| 61  57| 64  38| 42  34| 46  39| 48  39| 46  36| 43  34| 42  34
 TXNP5  48  41| 61  59| 65  41| 43  36| 49  40| 51  41| 48  39| 46  37| 44  37
 TXNP7  48  42| 63  62| 66  43| 46  38| 51  42| 52  44| 51  43| 50  40| 48  40
 TXNP9  49  43| 63  66| 67  45| 48  39| 52  44| 55  49| 57  47| 54  44| 50  44
"""


def test_reads_only_the_highs() -> None:
    report = parse_report(JULY, PUBLISHED)
    assert (report.station, report.version) == ("KNYC", "V4.2")
    assert report.cycle == datetime(2024, 7, 5, 19, tzinfo=UTC)
    first, second = report.highs[:2]
    assert (first.day, first.lead_hours, first.mean, first.sd) == (date(2024, 7, 6), 29, 89, 4)
    assert (first.p10, first.p25, first.p50, first.p75, first.p90) == (84, 87, 89, 91, 93)
    assert (second.day, second.lead_hours, second.mean) == (date(2024, 7, 7), 53, 90)
    assert report.highs[3].lead_hours == 101  # three digits, right after a divider


def test_a_run_early_in_the_day_includes_that_day() -> None:
    report = parse_report(DECEMBER, PUBLISHED)
    assert report.version == ""
    assert [(h.day.day, h.lead_hours, h.mean) for h in report.highs[:3]] == [
        (22, 17, 48),
        (23, 41, 62),
        (24, 65, 65),
    ]


def test_a_missing_value_drops_that_day_only() -> None:
    for gap in ("   ", "-99"):
        report = parse_report(DECEMBER.replace(" TXNMN  48", f" TXNMN {gap:>3}"), PUBLISHED)
        assert [h.day.day for h in report.highs[:2]] == [23, 24]


def test_text_in_another_format_is_an_error() -> None:
    with pytest.raises(NbmError, match="not an NBP"):
        parse_report("<html>", PUBLISHED)
    with pytest.raises(NbmError, match="TXNSD"):
        parse_report(JULY.replace("TXNSD", "OTHER"), PUBLISHED)


@pytest.mark.parametrize(
    ("now", "hour", "day"), [(0, 19, 21), (1, 1, 22), (6, 1, 22), (18, 13, 22), (23, 19, 22)]
)
def test_latest_cycle(now: int, hour: int, day: int) -> None:
    cycle = latest_cycle(datetime(2026, 12, 22, now, 59, tzinfo=UTC))
    assert (cycle.day, cycle.hour, cycle.minute) == (day, hour, 0)


# --------------------------------------------------------------------- archive


def test_finds_every_station_without_reading_the_whole_file() -> None:
    fake = FakeNbm()
    wanted = {"KNYC": [(40, 2)] * 3, "KAUS": [(70, 3)] * 3, "KPHL": [(45, 1)] * 3}
    fake.publish(CYCLE, wanted)

    async def scenario() -> None:
        async with fake.archive() as archive:
            for station, highs in wanted.items():
                report = await archive.fetch(CYCLE, station)
                assert report.station == station
                assert (report.highs[0].mean, report.highs[0].sd) == highs[0]
                assert report.published_at == datetime(2026, 12, 22, 20, 10, tzinfo=UTC)
            before = len(fake.requests)
            await archive.fetch(CYCLE, "KPHL")
            assert len(fake.requests) == before + 1  # it remembers where the station was

    asyncio.run(scenario())
    assert all("Range" in r.headers for r in fake.requests)


def test_a_station_out_of_order_is_still_found() -> None:
    fake = FakeNbm()
    fake.publish(CYCLE, {})

    async def scenario() -> None:
        async with fake.archive() as archive:
            assert (await archive.fetch(CYCLE, "46001")).station == "46001"

    asyncio.run(scenario())


def test_missing_files_and_stations() -> None:
    fake = FakeNbm()
    fake.publish(CYCLE, {})

    async def scenario() -> None:
        async with fake.archive() as archive:
            with pytest.raises(NbmNotFound, match="no station KZZZ"):
                await archive.fetch(CYCLE, "KZZZ")
            with pytest.raises(NbmNotFound, match="not in the archive"):
                await archive.fetch(CYCLE.replace(hour=13), "KNYC")

    asyncio.run(scenario())


def test_outages_are_retried_then_reported() -> None:
    fake = FakeNbm()
    fake.publish(CYCLE, {"KNYC": [(40, 2)] * 3})

    async def scenario() -> None:
        async with fake.archive() as archive:
            fake.failures = [503, 500]
            assert (await archive.fetch(CYCLE, "KNYC")).highs[0].mean == 40
            fake.failures = [503] * 4
            with pytest.raises(NbmError, match="503"):
                await archive.fetch(CYCLE, "KNYC")

    asyncio.run(scenario())
