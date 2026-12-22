# Runbook: portfolio service

## What it does

The `portfolio` service (WP1.7) is the profit and loss tracker. It works out what the bot holds, what it has made or lost, and what the account is worth. It never places an order.

The risk engine approves buys only while this service keeps the account value fresh.

Design choices, and what each column means, are in [ADR 0010](../adr/0010-portfolio-behaviour.md).

## Run it

```bash
make up
make docker-migrate
make docker-portfolio            # runs in the background and restarts itself
make logs SERVICE=portfolio
make docker-portfolio-stop       # new buys stop within 5 minutes
```

With a working local Python, `make portfolio` runs it in the foreground.

**Choose the starting money before the first run.** Paper mode starts with $1,000 of pretend money. For another amount, set `PORTFOLIO_PAPER_STARTING_CASH` in `.env` first. The first run records it, and it can't be changed after that.

## Check it on the demo exchange

```bash
make docker-demo-check           # makes a trade with demo money, if the account has none
make docker-portfolio-check      # or: make portfolio-check
```

It needs a demo key ([how to get one](kalshi-demo-key.md)) and refuses to run unless `KALSHI_ENV=demo`. It only reads. It works out positions, fees and payouts from every trade on the demo account and compares them with Kalshi's own records. It ends with `OK: our figures match Kalshi's records on the demo exchange.`

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `PORTFOLIO_PAPER_STARTING_CASH` | 1000 | Pretend money paper mode starts with |
| `PORTFOLIO_REFRESH_INTERVAL` | 30 | Seconds between updates of the account value (at most 60) |
| `PORTFOLIO_CHECK_INTERVAL` | 60 | Seconds between looking for results and checking the records |
| `PORTFOLIO_FILL_LOOKBACK_DAYS` | 3 | How far back trades are compared with Kalshi's (demo) |

In paper mode, results come from the exchange the ingester reads (`INGESTER_KALSHI_ENV`, or else `KALSHI_ENV`). Restart the service after a change.

## Metrics

On <http://localhost:9106/metrics>: `portfolio_equity_dollars`, `portfolio_open_positions`, `portfolio_figures_trusted`, `portfolio_settlements_total{outcome}`, `portfolio_checks_total{result}` and `portfolio_errors_total{where}`.

## When something looks wrong

- **Alert `Profit and loss figures don't agree`:** two sets of records differ, and the alert says which. New buys stop within 5 minutes. In demo mode, check whether someone traded the same market by hand. The service carries on by itself once a check passes. Don't edit the tables to make them match: find out which side is wrong first.
- **Alert `Unusual settlement`:** Kalshi paid something other than $0 or $1, for example because no weather data was published. The position stays open at its last price, and still counts toward the exposure limits. Recording it needs a code change.
- **It stops with `this paper account started with ...`:** `PORTFOLIO_PAPER_STARTING_CASH` was changed. Set it back to the amount in the message.
- **Heartbeat `no answer about ...`:** Kalshi couldn't be reached for a market's result. It tries again every minute.
- **Heartbeat `no price yet for ...`:** is the ingester running? The position counts at what it cost until a price arrives.
- **A finished market is still open:** weather results usually come the morning after. Nothing settles until Kalshi says `finalized`.
