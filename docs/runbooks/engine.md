# Runbook: engine service (weather model)

## What it does

The `engine` service (WP1.3) gives every open daily-high market a probability. When a new NBM forecast arrives, about four times a day, it predicts all brackets of each city and day, saves them in `predictions`, and publishes them for the strategy. It never trades.

How the model works is in [ADR 0011](../adr/0011-weather-model-v1.md). How good it is: [results](../models/weather-v1.md). In short, less accurate than Kalshi's own prices, so use it on fake money only.

## Run it

```bash
make up
make docker-migrate
make docker-signals              # collects the forecasts it needs
make docker-ingester             # collects the markets
make docker-engine               # runs in the background and restarts itself
make logs SERVICE=engine
make docker-engine-stop          # its predictions run out within 9 hours
```

With a working local Python, `make engine` runs it in the foreground. It refuses `MODE=live`.

**Starting it lets the strategy trade**, with fake money in paper mode, if the strategy, risk and execution services run too and trading is switched on.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `ENGINE_POLL_INTERVAL` | 15 | Seconds between looking for new forecasts and new markets |
| `ENGINE_METRICS_PORT` | 9107 | Metrics port (0 turns it off) |

## Train and test it

These need a local Python. They use public data and no key.

```bash
make model-data                  # downloads into data/weather; about 15 minutes the first time
make model-report                # scores the model on days it hasn't learned from
make model-train VERSION=1.1.0   # writes services/engine/src/engine/weather_v1.json
```

Always give new parameters a new version. Then set the old version's `status` in `model_versions` to `retired`, so only one is live.

## Metrics

On <http://localhost:9107/metrics>: `engine_predictions_total{model,station}`, `engine_newest_forecast_timestamp{station}`, `engine_incomplete_events` and `engine_errors_total{where}`.

## When something looks wrong

- **No predictions:** is there a recent `high_forecast` row in `raw_signals`? `make docker-signals-once` shows whether NBM can be reached. After 7 AM local standard time a city's market for that day gets no more predictions, which is normal.
- **`not understood` in the heartbeat:** an event's brackets don't cover every temperature exactly once. Kalshi may have changed the market's format, or the ingester missed one of its markets.
- **`already recorded with other parameters`:** the parameters file changed but its version didn't. Train again with a new version.
- **`model version is retired`:** someone changed its status in `model_versions`. The strategy ignores it.
