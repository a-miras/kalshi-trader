# 0009. Record every order book update

- Status: Accepted
- Date: 2026-12-22

## Context

The ingester already receives every order book change and publishes it on `md.books`. The database keeps much less: `orderbook_snapshots` gets a row when Kalshi sends a fresh snapshot, and one per market every 60 seconds. Changes between those rows are lost, and we found no Kalshi endpoint that returns past order books.

Live paper trading isn't affected, because it reads `md.books`. Anything that replays history is: the backtester (WP2.1), queue-position checks for resting orders, and the arbitrage scanner's recorded data (WP3.4).

Three other gaps stop the ingester from building a usable history today:

- It has no background service, so it records only while someone runs it in a terminal.
- It follows `KALSHI_ENV`, which is `demo` by default. Demo books are not real prices, and demo and production use the same tickers. Switching `KALSHI_ENV` for everything would break the demo checks.
- Stored market data doesn't say which exchange it came from.

Size matters. A 100-second sample of the 12 open `KXHIGHNY` markets on production (2026-12-22, about 1 PM New York time) showed at least 6 level changes a second and about 59 price levels per book. The sample polled REST, so it missed changes that happened between polls. At that rate, for New York alone:

| What is stored per change | Rough size per day, uncompressed |
| --- | --- |
| The whole book | 1 GB or more |
| Only the change | 80 MB or more |

The change rate comes from that one short sample. Row sizes were then measured in TimescaleDB with synthetic rows: about 215 bytes per change (20 once compressed) and 1.5 KB per snapshot (0.7 KB). If all seven cities are as busy as New York, that is about 1 GB a day, shrinking to about 0.2 GB a day after compression.

## Decision

**Store changes, and keep the snapshots.** A new hypertable, `orderbook_deltas`, gets one row per change applied to a synced book:

| Column | Type | Meaning |
| --- | --- | --- |
| `market_ticker` | text, foreign key to `markets` | |
| `received_ts` | timestamptz | When the ingester received it. Partition column, 1-day chunks |
| `seq` | bigint | WebSocket sequence number. Restarts on reconnect |
| `exchange_ts` | timestamptz, nullable | Kalshi's `ts_ms` |
| `clock` | bigint, nullable | Kalshi's exchange clock. Changes from one exchange event share it |
| `side` | `yes` or `no` | |
| `price` | `NUMERIC(5,4)` | |
| `delta` | signed `NUMERIC(12,2)` | Change in contracts at that price; never zero |
| `kalshi_env` | `demo` or `prod` | |

The primary key is `(market_ticker, received_ts, seq)`. `orderbook_snapshots` stays on its 60-second timer, so a replay never starts far from the moment it needs.

**Make gaps visible.** `orderbook_snapshots` gains `origin`: `exchange` (Kalshi sent it, after a start, reconnect or resync) or `timer` (our own copy). An `exchange` row means the changes just before it may be missing. A replay must treat the time between the previous stored row for that market and that snapshot as unknown, and must not trade in it. This also covers crashes, which can't write a "gap started" row.

**Label the exchange.** `orderbook_snapshots` and `trades_public` also gain `kalshi_env`. Both new columns are nullable on these two tables: existing rows stay null, meaning unknown, and are not used for replay.

**Write in batches.** Changes are buffered and written every second or every 500 rows, whichever is first, so the database never slows down book handling. The buffer is flushed on a clean stop. A crash can lose about the last second, which then appears as a gap. If the database is down the ingester exits, as it does now; it never drops changes silently.

**Compress, never delete.** Chunks of both order book tables older than 7 days are compressed. There is no retention policy.

**Keep fewer books in Redis.** `md.books` was capped at about 200,000 whole books. A book of ordinary size takes about 3 KB there, so a busy recorder would fill about 600 MB of memory. Consumers start from the newest entry and the database now holds the history, so the ingester caps it at 20,000 (`INGESTER_BOOK_STREAM_MAXLEN`). A consumer that falls further behind than that misses books.

**Follow all seven cities.** `INGESTER_SERIES` defaults to the daily-high series for every city the signals service covers.

**Run in the background.** Add an `ingester` Compose service with `make docker-ingester` and `make docker-ingester-stop`.

**Record production without touching the demo setup.** Optional `INGESTER_KALSHI_ENV`, `INGESTER_KALSHI_KEY_ID` and `INGESTER_KALSHI_PRIVATE_KEY_PATH` override the shared values for the ingester only. The ingester never places orders. Its production key should be read-only, which Kalshi's API supports through key scopes. The three values must be set together. In `demo` and `live` mode, where orders reach a real exchange, the ingester must read that same exchange.

No event schema or plugin interface changes, and no stream is added or removed.

## Alternatives considered

- **Whole book on every change, in the existing table.** No new table and simpler reads, but more than ten times the storage for the same information.
- **Archive the `md.books` stream.** It holds whole books too, and is trimmed at about 200,000 entries.
- **A separate database for production.** It keeps demo data apart without a new column, but every service and migration would then have to handle two databases.

## Consequences

- A book at any recorded moment is the latest snapshot before it plus the later changes, in `received_ts` order. The ingester makes `received_ts` strictly increasing for this; `seq` restarts on reconnect. `common.book_history.replay_book` does it, and refuses rows that contradict each other. Tests check that it rebuilds the published books exactly.
- `orderbook_deltas` becomes the 18th table. The README's table list, the models and the ingester runbook change with it.
- Existing consumers need no change: the API reads the latest snapshot, and the new columns are additions.
- Disk use grows without limit. New metrics report rows written and buffer size, and the runbook shows how to check table size.
- Rolling the migration back deletes the recorded changes.
- The migration only adds a table and nullable columns, so Postgres doesn't need a restart.
- Recording happens only while the computer running it is awake and online. Continuous history needs the VPS from WP1.10.
