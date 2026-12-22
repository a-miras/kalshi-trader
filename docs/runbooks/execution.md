# Runbook: execution service

## What it does

The `execution` service (WP1.6) turns each trade the risk engine approves into one order and follows it until it is filled or canceled.

- `MODE=paper`: orders are simulated against the live order book and public trades. Nothing is sent to Kalshi.
- `MODE=demo`: real orders on Kalshi's demo exchange, with demo money.
- `MODE=live`: refused until WP2.6.

Design choices, and what other services must do, are in [ADR 0008](../adr/0008-execution-behaviour.md).

## Run it

```bash
make up
make docker-migrate
make docker-execution            # runs in the background and restarts itself
make logs SERVICE=execution
make docker-execution-stop       # also cancels its waiting orders
```

With a working local Python, `make execution` runs it in the foreground.

It has nothing to do until the risk engine approves something, which needs the weather model (WP1.3) and the [portfolio service](portfolio.md). Paper mode also needs the ingester running. For realistic paper results the ingester must read Kalshi's production prices (`KALSHI_ENV=prod`, with a production key); demo prices are not real.

## Check it on the demo exchange

```bash
make docker-demo-check           # or: make demo-check
```

It needs a demo key ([how to get one](kalshi-demo-key.md)) and refuses to run unless `KALSHI_ENV=demo`. It places a 1-cent order, pretends the answer was lost, checks that exactly one order exists, cancels it, then buys and sells one contract with demo money. It ends with `OK: one order's whole life worked on the Kalshi demo exchange.`

If it says the fill was `skipped`, that market had nothing on offer. Try another with `uv run python -m execution demo-check --ticker <TICKER>`.

## Stop everything

- **`make docker-kill`** (or `make kill`) turns trading off and cancels every order. Resume from the dashboard.
- **The dashboard's stop button** turns trading off, and this service cancels the orders within about a second. It must be running for that.
- **`make docker-cancel-all`** cancels every order but leaves trading on.

In demo mode, turning trading off cancels every resting order on the account, including ones you placed by hand.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `EXECUTION_MAX_APPROVAL_AGE_SECONDS` | 30 | Older approvals are refused (at most 300) |
| `EXECUTION_UNCONFIRMED_SECONDS` | 60 | How long to look for an order Kalshi gave no answer on |
| `EXECUTION_GROUP_CONTRACTS_LIMIT` | 1000 | Contracts that may fill in 15 seconds before Kalshi cancels everything |

It also uses `RISK_MAX_BOOK_AGE`. Restart the service after a change.

## Why an order was refused or canceled

| Reason | Meaning |
| --- | --- |
| `trading is off` | The kill switch is on |
| `a newer forecast replaced it`, `the forecast expired` | The order was based on an old prediction |
| `the market is not open`, `the market closed` | |
| `the approval is too old` | Usually a backlog after a restart |
| `no fresh order book` | Paper only: no book in the last 5 seconds. Is the ingester running? |
| `post only cross` | The price moved, and the order would have bought at once |
| `not enough contracts on offer at the limit price` | Paper only: an order that takes filled in part or not at all |
| `unconfirmed` | Kalshi never confirmed the order. It was not sent again |
| `the paper simulator restarted` | Paper orders don't survive a crash |
| `not sent: ...` | Kalshi couldn't be reached before sending. Nothing was placed |

## Metrics

On <http://localhost:9105/metrics>: `execution_orders_total{status}`, `execution_fills_total{role}`, `execution_cancels_total{reason}`, `execution_unknown_outcomes_total`, `execution_errors_total{where}`, `execution_working_orders` and `execution_place_seconds`.

## When something looks wrong

- **Paper orders never fill:** that can be normal. A waiting order fills only after real trades use up everything ahead of it.
- **Alert `Trading stopped` about the order group limit:** more contracts filled in 15 seconds than allowed. Find out why before you resume.
- **Alert `Order not confirmed`:** check the demo website for the order. The sweep cancels it if it appears within 10 minutes.
- **Heartbeat `degraded`:** Postgres, Redis or Kalshi can't be reached. Orders can't be watched meanwhile, so run `make docker-cancel-all` if it lasts.
