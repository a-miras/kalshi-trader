"""Prometheus metrics for the ingester.

Each :class:`Metrics` has its own registry, so tests can create as many
ingesters as they like; :meth:`Metrics.serve` exposes it over HTTP.
"""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, start_http_server

__all__ = ["Metrics"]


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        r = self.registry
        self.book_updates = Counter(
            "ingester_book_updates", "Order book updates applied", ["kind"], registry=r
        )
        self.resyncs = Counter("ingester_resyncs", "Book resyncs after a sequence gap", registry=r)
        self.disconnects = Counter("ingester_disconnects", "WebSocket disconnects", registry=r)
        self.trades = Counter("ingester_trades", "New public trades stored", ["source"], registry=r)
        self.trade_gaps = Counter(
            "ingester_trade_gaps",
            "Times trades may have been missed and were backfilled",
            registry=r,
        )
        self.status_changes = Counter(
            "ingester_status_changes", "Market status changes", registry=r
        )
        self.snapshots = Counter("ingester_snapshots", "Book snapshots stored", registry=r)
        self.deltas = Counter("ingester_deltas", "Book changes stored", registry=r)
        self.unsaved_rows = Gauge(
            "ingester_unsaved_rows", "Book rows waiting to be stored", registry=r
        )
        self.book_checks = Counter(
            "ingester_book_checks",
            "Local book compared with a REST snapshot",
            ["result"],  # match, mismatch, skipped
            registry=r,
        )
        self.markets = Gauge("ingester_markets", "Markets subscribed", registry=r)
        self.synced_books = Gauge("ingester_synced_books", "Books currently synced", registry=r)
        self.connected = Gauge("ingester_connected", "1 while the WebSocket is up", registry=r)

    def serve(self, port: int) -> None:
        """Expose ``/metrics`` on ``port`` (in a background thread)."""
        start_http_server(port, registry=self.registry)
