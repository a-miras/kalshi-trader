# Runbook: risk engine

## What it does

The `risk` service (WP1.5) reads trade intents from `strat.intents` and answers each one on `risk.approved` or `risk.rejected`. It can approve fewer contracts than asked for. It never talks to Kalshi. The verdict and its reasons are also saved on the `decisions` row.

If anything it needs is missing, stale or broken, the answer is a rejection. While the service is stopped, nothing is approved.

Design choices, and what other services must do, are in [ADR 0006](../adr/0006-risk-engine-behaviour.md).

## Run it

```bash
make up
make docker-migrate
make docker-risk                 # runs in the background and restarts itself
make logs SERVICE=risk
make docker-risk-stop
```

With a working local Python, `make risk` runs it in the foreground.

It rejects every buy until the [portfolio service](portfolio.md) records a bankroll in `pnl_daily`. Until then its heartbeat says `degraded` with `bankroll: unknown`.

## Settings

The limits are the `RISK_*` values in `.env` (defaults in the README). How the service runs is `RISKSVC_*` (see `.env.example`). Restart the service after a change.

## Checks

A rejection reason starts with the name of the check:

| Check | Rejected when |
| --- | --- |
| `trading_enabled` | The kill switch is off for this mode |
| `max_intent_age` | The intent is over 30 seconds old |
| `market_open` | The market is unknown, not open, or past its close |
| `max_book_age` | The last order book is 5 or more seconds old, or none has arrived |
| `max_orders_per_minute` | 30 intents were approved in the last minute |
| `prediction` | It is missing, expired, for another market, or not what the strategy claims |
| `bankroll` | Today's equity is unknown or over 5 minutes old |
| `max_daily_loss`, `max_drawdown` | A loss limit is reached (this also trips the kill switch) |
| `kelly_fraction` | A quarter of full Kelly is already held, or there is no edge |
| `max_order_cost`, `max_market_exposure`, `max_event_exposure`, `max_category_exposure`, `max_total_exposure` | Not even one contract fits |
| `min_edge` | The edge after fees is under 3 cents (6 cents for prices under 10 cents) |
| `held_position` | A sell with nothing held to sell |
| `decision` | The strategy didn't save the decision first, or it differs |
| `internal_error` | The engine couldn't finish; the log has the details |

## Kill switch

- **Turn trading off:** the dashboard button, or `make docker-kill`, which also cancels every order. It stays off until you resume it.
- **Turn it on:** the dashboard only.
- **After a 5% daily loss:** it comes back on by itself after midnight UTC, once the day's first equity figure arrives. Resuming by hand on the same day trips it again. If you also press the stop button, it stays off.
- **After a 20% drawdown:** it stays off until you resume it. From then on, drawdown is measured from your equity at that moment.

Each change is in the audit log and sends an alert. Turning trading off stops new approvals, and the [execution service](execution.md) cancels resting orders within about a second. `make docker-kill` also cancels them itself, so it works while that service is stopped.

## Metrics

On <http://localhost:9103/metrics>: `risk_verdicts_total{verdict}`, `risk_failed_checks_total{check}`, `risk_errors_total{where}`, `risk_kill_switch_total{action}`, `risk_trading_enabled` and `risk_decision_seconds`.

## When something looks wrong

- **Everything is rejected with `max_book_age`:** is the ingester running? Quiet markets are also rejected, because books are only sent when they change.
- **Everything is rejected with `bankroll`:** the portfolio service isn't updating `pnl_daily`. It is stopped, or its records don't agree: see its [runbook](portfolio.md).
- **`internal_error`:** usually Postgres is down or not migrated. Check `make ps` and `make docker-migrate`.
