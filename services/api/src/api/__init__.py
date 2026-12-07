"""API backend (WP1.8).

The one place the dashboard talks to. It reads the system of record (Postgres)
and the event bus (Redis Streams) and offers:

* REST endpoints for the core tables: markets, signals, predictions, decisions,
  orders, fills, positions, settlements, daily P&L, bot state and audit log;
* a WebSocket that forwards live events from the bus;
* single-user login (one password, a signed session cookie);
* the kill switch, which flips ``bot_state.trading_enabled`` and writes the audit log;
* a public ``/health`` check. Every other route needs a session.

The API never talks to Kalshi and never places or cancels orders itself.
"""

__version__ = "0.1.0"
