"""Prometheus metrics for the API.

Each :class:`Metrics` has its own registry, so tests can build as many apps as
they like; :meth:`Metrics.serve` exposes it on its own port (not behind login).
"""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, start_http_server

__all__ = ["Metrics"]


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        r = self.registry
        self.requests = Counter(
            "api_requests", "HTTP requests handled", ["method", "route", "status"], registry=r
        )
        self.logins = Counter("api_logins", "Login attempts", ["result"], registry=r)
        self.kill_switch = Counter(
            "api_kill_switch_actions", "Kill switch trips and resumes", ["action"], registry=r
        )
        self.ws_clients = Gauge("api_ws_clients", "Open event WebSocket connections", registry=r)
        self.ws_events = Counter(
            "api_ws_events_sent", "Events forwarded to WebSocket clients", registry=r
        )

    def serve(self, port: int) -> None:
        """Expose ``/metrics`` on ``port`` (in a background thread)."""
        start_http_server(port, registry=self.registry)
