"""Prometheus metrics for the risk engine (own registry, so tests don't clash)."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, start_http_server

__all__ = ["Metrics"]


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        r = self.registry
        self.verdicts = Counter("risk_verdicts", "Intents judged", ["verdict"], registry=r)
        self.failed_checks = Counter(
            "risk_failed_checks", "Checks that rejected an intent", ["check"], registry=r
        )
        self.errors = Counter(
            "risk_errors",
            "Unexpected errors (each one is a rejection or a skipped check)",
            ["where"],  # intent, monitor, publish, decode, books
            registry=r,
        )
        self.kill_switch = Counter(
            "risk_kill_switch", "Kill switch changes by the risk engine", ["action"], registry=r
        )
        self.trading_enabled = Gauge(
            "risk_trading_enabled", "1 if trading is on for this mode", registry=r
        )
        self.latency = Histogram(
            "risk_decision_seconds",
            "Time to judge one intent",
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 5, 10),
            registry=r,
        )

    def serve(self, port: int) -> None:
        """Expose ``/metrics`` on ``port`` (in a background thread)."""
        start_http_server(port, registry=self.registry)
