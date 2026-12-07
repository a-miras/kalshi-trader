# API backend runbook

The API (`services/api`, WP1.8) is what the dashboard talks to. It reads Postgres and the Redis event bus, and it owns the dashboard login and the kill switch. It never talks to Kalshi and never places or cancels orders itself.

## First start

1. Add a password and a session secret to `.env`:

   ```bash
   make docker-api-secret        # prints a random secret
   ```

   ```dotenv
   API_PASSWORD=pick-a-long-password
   API_SESSION_SECRET=<the printed secret>
   ```

   The API refuses to start without both, so it is never left open by accident.

2. Start it (Postgres and Redis start too if they aren't running):

   ```bash
   make docker-api               # or `make api` where local Python works
   ```

3. Check it: open <http://localhost:8000/health>. You should see `{"status":"ok","database":true,"redis":true}`.

The port is published to `127.0.0.1` only, so other machines on your network can't reach it. Interactive API docs are at <http://localhost:8000/docs> (log in first with `POST /auth/login`).

Stop it with `make docker-api-stop`. Starting or stopping the API doesn't touch the ingester, the signals service or their data.

## Logging in from a script

```bash
curl -i -X POST localhost:8000/auth/login -H 'content-type: application/json' \
     -d '{"password": "..."}'
# copy the X-Session-Token header, then:
curl localhost:8000/overview -H "Authorization: Bearer <token>"
```

Sessions last `API_SESSION_HOURS` (12 by default). Changing `API_SESSION_SECRET` logs every session out. After 10 wrong passwords in 5 minutes, logins are refused until the 5 minutes pass.

## What it serves

| Route | What |
| --- | --- |
| `GET /health` | Public. Can the API reach Postgres and Redis? |
| `POST /auth/login`, `POST /auth/logout`, `GET /auth/session` | Login (sets an HttpOnly cookie), logout, "am I logged in?" |
| `GET /overview` | Kill switch state, latest equity, today's decisions, trades and fills |
| `GET /status` | Last heartbeat per service, newest stored book, trade and signal |
| `GET /markets`, `GET /markets/{ticker}` | Catalog; one market with its latest stored book |
| `GET /signals`, `GET /predictions` | Raw signals (NWS), model probabilities |
| `GET /decisions`, `/orders`, `/fills`, `/positions`, `/settlements`, `/pnl/daily` | Trading tables, filtered by `?mode=` (default `MODE`) |
| `GET /bot-state`, `POST /kill-switch`, `POST /kill-switch/resume` | Kill switch, per mode |
| `GET /settings`, `GET /audit-log` | Effective settings (no secrets), control history |
| `WS /ws/events` | Live events from the bus as JSON envelopes |

The full contract is `docs/api/openapi.json`. Regenerate it with `make openapi` after changing a route; a test fails if the committed file is out of date. The dashboard generates its TypeScript types from it.

Lists are newest first. Page with `?before=<timestamp of the last row>&limit=100`.

## Kill switch

`POST /kill-switch {"mode": "paper", "reason": "..."}` sets `bot_state.trading_enabled = false` for that mode, writes `audit_log` in the same transaction, and publishes a critical `alert` event. The execution service (WP1.6) cancels resting orders when trading goes off. Tripping is always allowed.

Turning trading back on needs a reason and `"confirm": true`:

```json
POST /kill-switch/resume
{"mode": "paper", "reason": "checked the fills, all fine", "confirm": true}
```

With `DASHBOARD_PUBLIC_DEMO=true` both return 403.

Settings are read only for now. Risk limits come from `RISK_*` in `.env`; change them there and restart the services.

## Live events

`/ws/events` sends each new event as one JSON envelope (schemas in `docs/events/`). Choose streams with `?stream=exec.fills&stream=strat.decisions`; the default is every stream except `md.books` and `md.trades`. Only events of the requested mode (`?mode=`, default `MODE`) are sent. It needs a session (cookie, or `?token=`), and a browser's origin must be in `API_ALLOWED_ORIGINS`.

## Metrics

Prometheus metrics are on port `API_METRICS_PORT` (9102) inside the container: request counts by route and status, login results, kill switch actions, open WebSockets and events sent.

## Troubleshooting

- **`API_PASSWORD` / `API_SESSION_SECRET` field required** in `make logs SERVICE=api`: add both to `.env`, then `make docker-api` again.
- **`/health` says `database: false`**: is Postgres up (`make ps`)? Has `make docker-migrate` run?
- **Every request is 401**: log in again; the session may have expired or the secret changed.
