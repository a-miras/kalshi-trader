"""A fake NBM archive (httpx.MockTransport): bulletins in NOAA's format, served by range."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx

from weather.nbm import NbmArchive

LISTED = ("086092", "2A1", *(f"K{a}{b}C" for a in "ABDMNPT" for b in "ABCDEFGHIJKLXYZ"), "46001")
"""Stations in a bulletin, in its order: alphabetical, apart from the end."""


async def no_sleep(_: float) -> None:
    return None


def block(station: str, cycle: datetime, highs: Sequence[tuple[int, int]], version: str) -> str:
    """One station. ``highs`` is (mean, sd) of each day's high; lows are 20 lower."""
    first = (24 - cycle.hour) % 24
    leads = [first + 12 * i for i in range(len(highs) * 2) if first + 12 * i >= 13]
    cells: dict[str, list[int]] = {
        k: [] for k in ("FHR", "TXNMN", "TXNSD", "1", "2", "5", "7", "9")
    }
    for i, lead in enumerate(leads):
        is_high = (cycle + timedelta(hours=lead)).hour == 0
        mean, sd = highs[i // 2]
        mean -= 0 if is_high else 20
        cells["FHR"].append(lead)
        cells["TXNMN"].append(mean)
        cells["TXNSD"].append(sd)
        for name, step in (("1", -2), ("2", -1), ("5", 0), ("7", 1), ("9", 2)):
            cells[name].append(mean + step * sd)
    lines = [
        f" {station:<7} NBM {version} NBP GUIDANCE   "
        f"{cycle.month:>2}/{cycle.day:02d}/{cycle.year}  {cycle.hour:02d}00 UTC"
    ]
    for name, values in cells.items():
        label = name if len(name) > 1 else f"TXNP{name}"
        lines.append(f" {label:<5}" + "".join(f"{v:>4}" for v in values))
    return "\n".join(line.ljust(80) for line in lines) + "\n"


@dataclass
class FakeNbm:
    """Serves the bulletins given to :meth:`publish`; everything else is 404."""

    files: dict[str, tuple[bytes, datetime]] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    failures: list[int] = field(default_factory=list)
    """Statuses to answer the next requests with."""

    def publish(
        self,
        cycle: datetime,
        highs: Mapping[str, Sequence[tuple[int, int]]],
        *,
        at: datetime | None = None,
        version: str = "V4.2",
    ) -> None:
        names = [*sorted({*LISTED[:-1], *highs}), LISTED[-1]]
        padding = "\n".join([" WSPP1" + "   5" * 18] * 20) + "\n"
        text = "1\n" + "".join(
            block(n, cycle, highs.get(n, [(50, 2)] * 3), version) + padding for n in names
        )
        path = f"/blend.{cycle:%Y%m%d}/{cycle:%H}/text/blend_nbptx.t{cycle:%H}z"
        self.files[path] = (text.encode(), at or cycle + timedelta(minutes=70))

    def archive(self) -> NbmArchive:
        return NbmArchive(transport=httpx.MockTransport(self._answer), sleep=no_sleep)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.failures:
            return httpx.Response(self.failures.pop(0))
        if request.url.path not in self.files:
            return httpx.Response(404)
        content, at = self.files[request.url.path]
        headers = {"Last-Modified": format_datetime(at.astimezone(UTC), usegmt=True)}
        wanted = re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers.get("Range", ""))
        if wanted is None:
            return httpx.Response(200, content=content, headers=headers)
        start, end = int(wanted[1]), int(wanted[2])
        headers["Content-Range"] = f"bytes {start}-{end}/{len(content)}"
        return httpx.Response(206, content=content[start : end + 1], headers=headers)
