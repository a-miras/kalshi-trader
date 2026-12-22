# Runbook: strategy service

## What it does

The `strategy` service (WP1.4) compares each prediction with the live order book after fees. When a trade looks worth it, it saves the decision and sends a trade intent to the risk engine. It never places orders. Skips are saved too, with the reason, and appear in the dashboard's decision feed.

Design choices, and what other services must do, are in [ADR 0007](../adr/0007-strategy-behaviour.md).

## Run it

```bash
make up
make docker-migrate
make docker-strategy             # runs in the background and restarts itself
make logs SERVICE=strategy
make docker-strategy-stop
```

With a working local Python, `make strategy` runs it in the foreground.

It has nothing to do until the [engine](engine.md) publishes predictions (`make docker-engine`). It also needs the ingester running, for order books.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `STRATEGY_MODEL_WEIGHT` | 0.5 | How much to trust the model against the market's own price (1 = only the model) |
| `STRATEGY_ALLOW_TAKE` | false | Whether it may buy at once, or only place waiting orders |
| `STRATEGY_TAKE_EDGE` | 0.06 | Profit per contract after fees needed to buy at once |
| `STRATEGY_EXIT_EDGE` | 0.03 | How much more than their worth held contracts must fetch to be sold |
| `STRATEGY_RETRY_SECONDS` | 300 | Wait after a refusal before asking again on the same prediction |

It also uses `RISK_MIN_EDGE`, `RISK_LOW_PRICE_THRESHOLD`, `RISK_LOW_PRICE_EXTRA_MARGIN`, `RISK_MAX_ORDER_COST` and `RISK_MAX_BOOK_AGE`. Restart the service after a change.

## Decisions

A reason starts with a code:

| Code | Meaning |
| --- | --- |
| `make` | Asked for a waiting order |
| `take` | Asked to buy at once |
| `exit` | Asked to sell contracts it holds |
| `edge_too_small` | The best option doesn't leave enough after fees |
| `wide_spread` | Bid and ask are more than 10 cents apart |
| `no_price`, `no_size` | No buyers or no sellers, or not even one contract fits |
| `fees_unknown` | The market's fee type isn't supported |
| `book_stale` | No order book in the last 5 seconds |
| `prediction_expired` | The model hasn't published a newer prediction |
| `market_closed`, `trading_off` | The market isn't open, or the kill switch is on |

Each reason is saved once per prediction. While a request or order is in progress in a market, nothing is saved for it.

## Metrics

On <http://localhost:9104/metrics>: `strategy_decisions_total{strategy,outcome,reason}`, `strategy_predictions_total{result}`, `strategy_errors_total{where}`, `strategy_markets` and `strategy_decision_seconds`.

## When something looks wrong

- **No decisions at all:** is a model publishing predictions, and is its version `live` in `model_versions`? `strategy_predictions_total{result="not_live"}` counts the ignored ones.
- **Only `book_stale`:** is the ingester running? Books are only sent when they change, so a quiet market waits for its next change.
- **A market went silent:** a request or order is in progress there. Look for a working order, or a fill that isn't in `positions`.
- **Heartbeat `degraded`:** usually Postgres or Redis is down, or the database isn't migrated. Check `make ps` and `make docker-migrate`.
