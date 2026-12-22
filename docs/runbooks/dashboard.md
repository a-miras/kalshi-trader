# Dashboard runbook

The dashboard (`dashboard/`, WP1.9) is a Next.js web app for watching the bot: equity and P&L, positions, trades as they happen, history, and the kill switch. It reads everything through the API (`docs/runbooks/api.md`).

## Start it

1. Set `API_PASSWORD` and `API_SESSION_SECRET` in `.env` (see the API runbook). The password is what you type on the login page.
2. Start the API and the dashboard:

   ```bash
   make docker-dashboard
   ```

   The first build takes a few minutes; later starts are quick. Postgres and Redis start too if they aren't running.

3. Open <http://localhost:3000> and log in.

Stop both with `make docker-dashboard-stop`. Starting or stopping the dashboard doesn't touch the ingester, the signals service or their data.

Both ports are published to `127.0.0.1` only, so other machines can't reach them.

## Pages

| Page | What it shows |
| --- | --- |
| Overview | Equity, P&L today, realized P&L, today's activity, equity curve, kill switch for the current mode, whether data is flowing (books, trades, weather, service heartbeats), open positions, latest trades |
| Live trades | A live feed of trades, orders, decisions (including skips), position changes and alerts, plus recent trades and decisions |
| History | Trades, orders, decisions and settlements, newest first, with "Load older" |
| Settings | Kill switch for paper, demo and live; risk limits (read only); audit log |

The header shows the mode (`MODE` in `.env`) and whether trading is on. The trade tables stay empty until the strategy, risk, execution and portfolio services run and the weather model (WP1.3) makes predictions. "P&L today" is how far the account value has moved since midnight UTC, after fees.

## How it connects

- Pages call `/api/...` on the dashboard's own address. Next.js forwards those to the API, so the login cookie stays on one site.
- The live feed opens a WebSocket straight to the API at `ws://<same host>:8000/ws/events`. If you change `API_PORT`, rebuild with `NEXT_PUBLIC_API_PORT` set to match.
- Money, prices and counts arrive as exact decimal strings and are formatted without floating point (`src/lib/format.ts`). Only the equity chart converts to numbers, to place the line.

## Development

Needs Node 22 where it can run (not on a PC where Smart App Control blocks it; use Docker there).

```bash
make install        # Python packages and dashboard/node_modules
make api            # terminal 1: API on :8000
make dashboard      # terminal 2: dev server on :3000
```

After changing an API route, run `make openapi`. It re-exports `docs/api/openapi.json` and regenerates `dashboard/src/lib/api-types.ts`; a test fails if either is stale. Event payload types (`src/lib/events.ts`) are checked against `docs/events/*.json` by a test.

`make lint typecheck test` runs ESLint, `tsc` and Vitest for the dashboard alongside the Python checks.

## Troubleshooting

- **Stuck on "Loading…" or "Can't reach the API"**: is the API up? Open <http://localhost:8000/health>. Check `make logs SERVICE=api`.
- **Live feed says "Reconnecting…"**: the WebSocket can't reach `localhost:8000`, or your session expired (log out and in). Open the dashboard as `localhost:3000` or `127.0.0.1:3000`; other addresses need adding to `API_ALLOWED_ORIGINS`.
- **Login says "wrong password"**: it's `API_PASSWORD` from `.env`. After a change, restart with `make docker-dashboard`.
