"""Prometheus metrics for the portfolio service (own registry, so tests don't clash)."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, start_http_server

__all__ = ["Metrics"]


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        r = self.registry
        self.equity = Gauge("portfolio_equity_dollars", "Account value", registry=r)
        self.open_positions = Gauge("portfolio_open_positions", "Markets held now", registry=r)
        self.trusted = Gauge(
            "portfolio_figures_trusted",
            "1 while the checks pass and the account value is being updated",
            registry=r,
        )
        self.settlements = Counter(
            "portfolio_settlements", "Markets settled", ["outcome"], registry=r
        )
        self.checks = Counter(
            "portfolio_checks", "Checks of our own records", ["result"], registry=r
        )
        self.errors = Counter("portfolio_errors", "Unexpected errors", ["where"], registry=r)

    def serve(self, port: int) -> None:
        """Expose ``/metrics`` on ``port`` (in a background thread)."""
        start_http_server(port, registry=self.registry)
