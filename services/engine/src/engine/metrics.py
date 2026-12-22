"""Prometheus metrics for the engine (own registry, so tests don't clash)."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, start_http_server

__all__ = ["Metrics"]


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        r = self.registry
        self.predictions = Counter(
            "engine_predictions", "Predictions saved", ["model", "station"], registry=r
        )
        self.incomplete_events = Gauge(
            "engine_incomplete_events",
            "Events left out because their brackets don't cover every temperature",
            registry=r,
        )
        self.newest_forecast = Gauge(
            "engine_newest_forecast_timestamp",
            "Unix time of the newest forecast run read",
            ["station"],
            registry=r,
        )
        self.errors = Counter("engine_errors", "Unexpected errors", ["where"], registry=r)

    def serve(self, port: int) -> None:
        """Expose ``/metrics`` on ``port`` (in a background thread)."""
        start_http_server(port, registry=self.registry)
