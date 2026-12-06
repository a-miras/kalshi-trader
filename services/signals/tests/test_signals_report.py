"""The coverage report behind ``make signals-report``."""

from datetime import UTC, datetime, timedelta

from signals.report import coverage_report
from signals.store import StoredKey

END = datetime(2026, 12, 8, 18, 0, tzinfo=UTC)
START = END - timedelta(hours=48)


def _keys(
    name: str, subject: str, every: timedelta, skip: tuple[int, int] | None = None
) -> list[StoredKey]:
    keys = []
    at = START + timedelta(minutes=5)
    i = 0
    while at <= END:
        if skip is None or not skip[0] <= i < skip[1]:
            keys.append(StoredKey("nws", name, subject, at, at, "h"))
        at += every
        i += 1
    return keys


def test_complete_coverage_passes() -> None:
    keys = _keys("observation", "KNYC", timedelta(hours=1)) + _keys(
        "hourly_forecast", "KNYC", timedelta(hours=3)
    )
    report = coverage_report(
        keys, stations=["KNYC"], products=["observation", "hourly_forecast"], start=START, end=END
    )
    assert report.ok, [r.line() for r in report.rows]
    assert report.summary() == "48 hours of signals, 2 series: PASS"
    assert report.rows[0].rows == 48


def test_a_long_gap_fails() -> None:
    keys = _keys("observation", "KNYC", timedelta(hours=1), skip=(10, 13))  # 4 hours missing
    report = coverage_report(
        keys, stations=["KNYC"], products=["observation"], start=START, end=END
    )
    assert not report.ok
    [row] = report.rows
    assert row.largest_gap == timedelta(hours=4)
    assert row.line().startswith("FAIL KNYC")
    assert report.summary() == "48 hours of signals, 1 series: FAIL (1 of 1 series)"


def test_missing_series_and_late_starts_fail() -> None:
    late = [
        k
        for k in _keys("observation", "KNYC", timedelta(hours=1))
        if k.fetched_at > START + timedelta(hours=5)
    ]
    report = coverage_report(
        late, stations=["KNYC", "KMDW"], products=["observation"], start=START, end=END
    )
    by_station = {r.subject: r for r in report.rows}
    assert not by_station["KNYC"].ok  # nothing for the first 5 hours
    assert by_station["KMDW"].rows == 0 and not by_station["KMDW"].ok
    assert not report.ok


def test_rows_outside_the_window_do_not_count() -> None:
    early = [StoredKey("nws", "observation", "KNYC", START - timedelta(hours=1), START, "h")]
    report = coverage_report(
        early, stations=["KNYC"], products=["observation"], start=START, end=END
    )
    assert report.rows[0].rows == 0
