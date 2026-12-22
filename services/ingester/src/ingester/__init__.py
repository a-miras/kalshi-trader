"""Market data ingester (WP1.1).

Keeps a live, exact copy of Kalshi's order books for the configured series and
puts market data on the bus and in the database:

* syncs series, events and markets from REST into ``series``/``events``/``markets``;
* streams order books, public trades and market lifecycle over the WebSocket;
* publishes ``book.updated``, ``trade.public`` and ``market.status`` events;
* stores every order book change, book snapshots on a timer, every public trade,
  and status changes;
* recovers from disconnects and sequence gaps, and backfills trades it missed;
* checks its books against REST snapshots and reports the match rate.
"""
