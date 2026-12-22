"""Prometheus metrics for the execution service (own registry, so tests don't clash)."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, start_http_server

__all__ = ["Metrics"]


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        r = self.registry
        self.orders = Counter("execution_orders", "Order state changes", ["status"], registry=r)
        self.fills = Counter("execution_fills", "Fills recorded", ["role"], registry=r)
        self.cancels = Counter(
            "execution_cancels", "Cancels requested by us", ["reason"], registry=r
        )
        self.unknown = Counter(
            "execution_unknown_outcomes", "Orders Kalshi gave no clear answer to", registry=r
        )
        self.errors = Counter(
            "execution_errors",
            "Unexpected errors",
            ["where"],  # approvals, market, monitor, order, sweep, decode
            registry=r,
        )
        self.working = Gauge("execution_working_orders", "Orders not finished yet", registry=r)
        self.latency = Histogram(
            "execution_place_seconds",
            "Time from reading an approval to the venue's answer",
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 5, 10, 30),
            registry=r,
        )

    def serve(self, port: int) -> None:
        """Expose ``/metrics`` on ``port`` (in a background thread)."""
        start_http_server(port, registry=self.registry)
