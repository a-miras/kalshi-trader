# Runbook: market data ingester

The ingester (`services/ingester`, WP1.1) keeps an exact live copy of Kalshi's order books for the series in `INGESTER_SERIES`. It never places orders.

It reads market data from `KALSHI_ENV`, which is demo by default, unless it has [its own production key](#record-real-prices). The WebSocket needs a signed connection, so a demo API key is enough; see [kalshi-demo-key.md](kalshi-demo-key.md).

## What it does

| Data | Published to | Stored in |
| --- | --- | --- |
| Series, events, markets (REST, on start and every 10 minutes) | n/a | `series`, `events`, `markets` |
| Order books (WebSocket snapshot + deltas) | `md.books` (`book.updated`) on every change | `orderbook_deltas` on every change; `orderbook_snapshots` on every exchange snapshot and every `INGESTER_SNAPSHOT_INTERVAL` seconds |
| Public trades (WebSocket `trade`) | `md.trades` (`trade.public`) | `trades_public` |
| Market lifecycle (WebSocket `market_lifecycle_v2`) | `md.status` (`market.status`) | `markets.status`, `markets.result` |
| Health | `sys.heartbeats` every 10 s | n/a |

Contract counts are exact decimals, because Kalshi allows fractional contracts (ADR 0004). Stream entries hold one JSON field, `event` (ADR 0005).

## Run it

```bash
make up && make migrate     # Postgres and Redis
make seed                   # sync the catalog once (also done on start)
make ingester               # run in the foreground; Ctrl+C stops it
make docker-ingester        # or: run in the background, restarting itself
make docker-ingester-stop
```

Metrics are served at `http://localhost:9101/metrics`. The most useful ones:

- `ingester_connected`: 1 while the WebSocket is up.
- `ingester_synced_books` vs `ingester_markets`: every book should be synced.
- `ingester_book_checks_total{result="mismatch"}`: should stay 0.
- `ingester_deltas_total`: book changes stored. It should keep rising while markets are open.
- `ingester_unsaved_rows`: rows waiting to be written. It should stay near 0; at 100,000 the ingester stops rather than lose rows silently.
- `ingester_resyncs_total`, `ingester_disconnects_total`, `ingester_trade_gaps_total`: recoveries.

### Record real prices

Demo books aren't real prices, so a useful history has to come from production. The ingester can read production while everything else stays on demo:

1. Create a **production** API key on kalshi.com, separate from any key used for trading. Kalshi's API supports keys with only the `read` scope; choose read-only if the page offers it. The ingester never places orders either way.
2. Save the private key as `secrets/kalshi-prod-read.pem`. `secrets/` is gitignored.
3. In `.env`:

   ```
   INGESTER_SERIES=KXHIGHNY,KXHIGHCHI,KXHIGHMIA,KXHIGHAUS,KXHIGHLAX,KXHIGHDEN,KXHIGHPHIL
   INGESTER_KALSHI_ENV=prod
   INGESTER_KALSHI_KEY_ID=<the key id>
   INGESTER_KALSHI_PRIVATE_KEY_PATH=./secrets/kalshi-prod-read.pem
   ```

4. `make docker-migrate`, then `make docker-ingester`.

The three `INGESTER_KALSHI_*` values go together: setting only some of them is refused. So is reading one exchange while placing real orders on another (`MODE=demo` or `live`). Every stored book row and trade says which exchange it came from (`kalshi_env`).

Recording stops while the computer is asleep or offline. That time can't be filled in later.

### Recorded history

`orderbook_snapshots` holds whole books and `orderbook_deltas` every change between them. `common.book_history.replay_book` turns one market's rows, ordered by `received_ts`, back into the books that were live at the time (ADR 0009). Filter both tables to one `kalshi_env`, and skip snapshots whose `origin` is null: they predate the recording.

A snapshot with `origin = 'exchange'` follows a start, reconnect or resync, so changes just before it may be missing. The replay marks that time as unknown; don't trade in it.

Rows are written about once a second. Both tables are compressed after 7 days, and nothing is deleted. To see how much space they use:

```sql
SELECT hypertable_name, pg_size_pretty(hypertable_size(hypertable_name::regclass))
FROM timescaledb_information.hypertables;
```

### Running inside Docker

If the local Python can't run (for example, Windows Smart App Control blocks the unsigned `python.exe` in `.venv`), use the `docker-*` targets. They build a small Python image (`infra/python.Dockerfile`) and run the same commands in a container on the compose network, so only Docker Desktop is needed:

```bash
make up
make docker-migrate                    # = make migrate
make docker-seed                       # = make seed
make docker-book-check MINUTES=60      # = make book-check
make docker-ingester                   # = make ingester, in the background
```

The container reads `.env` but uses the compose hostnames for Postgres and Redis. The image never contains `.env` or keys: `secrets/` is mounted read-only at `/app/secrets`, so `KALSHI_PRIVATE_KEY_PATH` must be a relative path such as `./secrets/kalshi-demo.pem`.

## Acceptance check: local books match REST for an hour

```bash
make book-check MINUTES=60
```

This runs the ingester for an hour and compares one market's local book with `GET /markets/{ticker}/orderbook` every 30 seconds. A difference is re-checked 2 seconds later with fresh copies of both, because the two views aren't taken at the same instant. It prints, for example:

```
120 checks: 120 matched, 0 mismatched (100.00% match rate); 0 skipped while resyncing
```

It exits 1 if any difference persisted, or if nothing could be checked. "Skipped" means the book was resyncing at that moment, which is expected around disconnects.

## How it recovers

- **Missing book messages (sequence gap):** the book is marked unsynced, a fresh snapshot is requested, and nothing is published for that book until the snapshot arrives. If no snapshot arrives within 5 s, the ingester reconnects.
- **Disconnect:** it reconnects with backoff and resubscribes. Every book gets a fresh snapshot.
- **Snapshot races:** Kalshi can deliver a market's snapshot a moment after deltas that are newer than it, for example when a market maker moves its quotes just as we subscribe. Deltas are ordered by Kalshi's exchange `clock`: the ones that arrive before the snapshot are buffered and replayed if they're newer, and deltas the snapshot already includes are ignored. Before this fix, those deltas were dropped, and the first demo book check found 5 markets whose ladders sat 1 to 3 cents off for the whole hour.
- **Several deltas with one clock:** one exchange event, such as an amended quote or a trade, can change several levels, and all its deltas carry the same `clock`. Only the snapshot's clock decides what to skip; live deltas are applied in `seq` order. Before this fix the second delta of each such event was skipped, and the second demo book check found books one contract short of REST (85.84% match rate) plus many `count would be -1` resyncs.
- **Missed trades:** after a disconnect, or a gap in the trade channel, trades since the last one seen are fetched from `GET /markets/trades`. Storage drops duplicates by trade id, so each trade is published once.
- **New markets:** a re-sync every 10 minutes, or right after Kalshi announces a market in a followed series, reopens the WebSocket with the new list.
- **Database or Redis down:** the ingester exits with the error. Docker restarts it when it runs in the background, and it re-syncs from scratch on start. Book changes from about the last second may be lost; the fresh exchange snapshots mark that gap.

## When something looks wrong

- **`book-check` reports mismatches:** check the logged detail (`local book differs from REST`). A persistent difference means a bug in delta handling. Capture the log lines and the market ticker, then restart the ingester to resync.
- **`ingester_synced_books` stays below `ingester_markets`:** look for `books resyncing` or `websocket disconnected` in `make logs`. Repeated auth errors mean the key id or key file is wrong.
- **No markets streamed** (`no live markets in the followed series`): the series has no open events right now, or `INGESTER_SERIES` is misspelled.
