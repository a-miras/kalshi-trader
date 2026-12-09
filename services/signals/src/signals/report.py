"""Coverage report: did every station and product collect data, without long gaps?

``python -m signals report --hours 48`` is WP1.2's acceptance check. For each
configured station and each product it looks at when signals were fetched in the
window and fails if a series is empty or has a gap longer than its limit
(including from the window's start to the first row, and from the last row to
now). Forecasts are stored at least every 3 hours even when unchanged, and
observations arrive about hourly, so the limits below leave some slack for NWS
outages that retries ride out.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import pairwise

from signals.store import StoredKey

__all__ = ["DEFAULT_MAX_GAPS", "Coverage", "CoverageReport", "coverage_report"]

DEFAULT_MAX_GAPS: Mapping[str, timedelta] = {
    "gridpoint_forecast": timedelta(hours=4),
    "hourly_forecast": timedelta(hours=4),
    "observation": timedelta(hours=2),
}


@dataclass(frozen=True, slots=True)
class Coverage:
    product: str
    subject: str
    rows: int
    largest_gap: timedelta
    max_gap: timedelta

    @property
    def ok(self) -> bool:
        return self.rows > 0 and self.largest_gap <= self.max_gap

    def line(self) -> str:
        status = "ok  " if self.ok else "FAIL"
        hours = self.largest_gap.total_seconds() / 3600
        limit = self.max_gap.total_seconds() / 3600
        return (
            f"{status} {self.subject:<6} {self.product:<19} {self.rows:>5} rows, "
            f"largest gap {hours:.1f} h (limit {limit:.1f} h)"
        )


@dataclass(slots=True)
class CoverageReport:
    start: datetime
    end: datetime
    rows: list[Coverage] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.rows) and all(r.ok for r in self.rows)

    def summary(self) -> str:
        failed = sum(not r.ok for r in self.rows)
        hours = (self.end - self.start).total_seconds() / 3600
        verdict = "PASS" if self.ok else f"FAIL ({failed} of {len(self.rows)} series)"
        return f"{hours:.0f} hours of signals, {len(self.rows)} series: {verdict}"


def coverage_report(
    keys: Iterable[StoredKey],
    *,
    stations: Sequence[str],
    products: Sequence[str],
    start: datetime,
    end: datetime,
    max_gaps: Mapping[str, timedelta] = DEFAULT_MAX_GAPS,
) -> CoverageReport:
    """Check that each (product, station) has rows across ``[start, end]``."""
    times: dict[tuple[str, str], list[datetime]] = defaultdict(list)
    for key in keys:
        if start <= key.fetched_at <= end:
            times[(key.name, key.subject)].append(key.fetched_at)
    report = CoverageReport(start, end)
    for product in products:
        limit = max_gaps.get(product, timedelta(hours=4))
        for station in stations:
            fetched = sorted(times.get((product, station), []))
            edges = [start, *fetched, end]
            largest = max(b - a for a, b in pairwise(edges))
            report.rows.append(Coverage(product, station, len(fetched), largest, limit))
    return report
