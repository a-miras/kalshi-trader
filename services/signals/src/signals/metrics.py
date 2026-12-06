"""Prometheus metrics for the signals service.

Each :class:`Metrics` has its own registry, so tests can create as many services
as they like; :meth:`Metrics.serve` exposes it over HTTP.
"""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, start_http_server

__all__ = ["Metrics"]


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        r = self.registry
        self.runs = Counter(
            "signals_runs",
            "Provider runs",
            ["job", "result"],  # ok, partial (some stations failed), failed
            registry=r,
        )
        self.station_errors = Counter(
            "signals_station_errors",
            "Stations that failed in a run",
            ["job", "station"],
            registry=r,
        )
        self.stored = Counter("signals_stored", "Signals stored", ["job"], registry=r)
        self.unchanged = Counter(
            "signals_unchanged", "Fetched signals skipped as repeats", ["job"], registry=r
        )
        self.duration = Histogram(
            "signals_run_seconds",
            "Provider run duration",
            ["job"],
            buckets=(1, 2, 5, 10, 20, 30, 60, 120, 300),
            registry=r,
        )
        self.last_success = Gauge(
            "signals_last_success_timestamp",
            "Unix time of the last run where every station succeeded",
            ["job"],
            registry=r,
        )

    def serve(self, port: int) -> None:
        """Expose ``/metrics`` on ``port`` (in a background thread)."""
        start_http_server(port, registry=self.registry)
