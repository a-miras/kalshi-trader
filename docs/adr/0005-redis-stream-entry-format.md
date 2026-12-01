# 0005. Redis Streams entry format

- Status: Accepted
- Date: 2026-12-01

## Context

The README fixes the event envelope and the stream names, but not how an envelope is laid out inside a Redis Streams entry. WP1.1 (the ingester) is the first service to publish, and every consumer written in parallel (strategy, risk, API) has to read what it writes.

## Decision

- **One field per entry.** Each event is one `XADD` to its type's stream (`EVENT_SPECS` in `common.events`). The entry has a single field, `event`, holding the JSON envelope exactly as `common.events.encode` produces it. Money, prices and counts are strings inside that JSON.
- **Shared helpers in `common.bus`:**
  - `RedisPublisher` writes entries;
  - `decode_entry` turns an `XREAD`/`XRANGE` entry back into a validated `Envelope`;
  - services depend on the small `Publisher` protocol, so tests and backtests can use `InMemoryPublisher`.
- **High-volume streams are capped:** `md.books` and `md.trades` are trimmed with `MAXLEN ~ 200000`. The database is the record of history, and a stream only needs to cover consumers catching up after a restart. Other streams aren't trimmed yet.

## Consequences

- A consumer reads the `event` field and calls `decode_entry`. It never needs per-field parsing, and the payload is validated against its schema on the way in.
- Storing the whole envelope as one string means Redis can't filter on payload fields. Nothing needs that today, because consumer groups read whole streams.
- If trimming ever drops entries a slow consumer hasn't read, that consumer must rebuild from the database. Consumer groups and acknowledgement are left to the first consuming service.
