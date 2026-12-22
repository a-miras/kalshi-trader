"""Prometheus metrics for the strategy service (own registry, so tests don't clash)."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, start_http_server

__all__ = ["Metrics"]


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        r = self.registry
        self.decisions = Counter(
            "strategy_decisions",
            "Decisions saved, by outcome and reason code",
            ["strategy", "outcome", "reason"],
            registry=r,
        )
        self.predictions = Counter(
            "strategy_predictions", "Predictions received", ["result"], registry=r
        )  # accepted, not_live, expired
        self.errors = Counter("strategy_errors", "Unexpected errors", ["where"], registry=r)
        self.markets = Gauge(
            "strategy_markets", "Markets with a prediction that can be traded", registry=r
        )
        self.latency = Histogram(
            "strategy_decision_seconds",
            "Time to handle one book or prediction",
            buckets=(0.0005, 0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.5, 1, 5),
            registry=r,
        )

    def serve(self, port: int) -> None:
        """Expose ``/metrics`` on ``port`` (in a background thread)."""
        start_http_server(port, registry=self.registry)
