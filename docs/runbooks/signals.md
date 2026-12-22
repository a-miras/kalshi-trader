# Runbook: weather signals

## What it does

The `signals` service (WP1.2) fetches National Weather Service data from `api.weather.gov` for each configured station, stores it in `raw_signals`, and publishes each new row as `signal.raw` on `sig.raw`.

| Product (`raw_signals.name`) | NWS endpoint | Default schedule (UTC) | `valid_from` / `valid_to` |
| --- | --- | --- | --- |
| `gridpoint_forecast` | `/gridpoints/{office}/{x},{y}` | every 30 minutes | the whole forecast grid |
| `hourly_forecast` | `/gridpoints/{office}/{x},{y}/forecast/hourly` | every 30 minutes | first to last hourly period |
| `observation` | `/stations/{id}/observations` | every 10 minutes | the reading's timestamp |

Those rows have `provider = "nws"`. Two more sources feed the weather model (WP1.3):

| Signal (`provider`, `name`) | Source | Default schedule (UTC) | `valid_from` / `valid_to` |
| --- | --- | --- | --- |
| `nbm`, `high_forecast` | NBM station forecasts in NOAA's public S3 archive | looks every 10 minutes; a new run arrives 4 times a day | the run's time / empty |
| `kalshi`, `final_high` | Kalshi's settled daily-high markets (public, real exchange, no key) | hourly | the weather day |

Every row has `subject` = the station id. `fetched_at` is when the response arrived, so backtests only see data that existed at their decision time.

- **Gridpoint forecasts** keep the layers a temperature model needs (temperature, max/min temperature, dewpoint, humidity, sky cover, wind, precipitation). Each value is NWS's own `{"valid_time": "<start>/<ISO duration>", "value": ...}` in the layer's unit (`uom`, usually `wmoUnit:degC`).
- **Hourly forecasts** keep each period's start, end, temperature and unit (usually °F), dewpoint, humidity, chance of precipitation, wind and short text.
- **Observations** keep the METAR text (`raw_message`) and each quantity as `{"unit", "value", "qc"}` (NWS's quality-control flag).

Default stations are the ones Kalshi's original daily-high series settle on:

| Station | City | Kalshi series |
| --- | --- | --- |
| `KNYC` | New York, Central Park | `KXHIGHNY` |
| `KMDW` | Chicago, Midway | `KXHIGHCHI` |
| `KMIA` | Miami | `KXHIGHMIA` |
| `KAUS` | Austin, Bergstrom | `KXHIGHAUS` |
| `KLAX` | Los Angeles | `KXHIGHLAX` |
| `KDEN` | Denver | `KXHIGHDEN` |
| `KPHL` | Philadelphia | `KXHIGHPHIL` |

Check a market's rules on Kalshi before trading it: the settlement station is named there, and the source is The Weather Company's final number for it (local standard time). `final_high` stores that number each day.

## What is stored, and when

- A forecast is stored when NWS updates it (its content changes). An unchanged forecast is stored again every 3 hours, so the table shows it was still current.
- Each observation is stored once. If NWS later fills in a quality-controlled value (up to about 20 minutes late), the corrected reading is stored as a new row with a later `fetched_at`.
- `values.content_hash` identifies the content, so a restarted service doesn't store repeats.
- The `sig.raw` stream is capped at about 20,000 entries (`SIGNALS_STREAM_MAXLEN`). The table is the record.

## Run it

Set `NWS_USER_AGENT` in `.env` to something that identifies you with a contact, for example `kalshi-trader (you@example.org)`. NWS requires a User-Agent and uses the contact if something goes wrong.

With a working local Python:

```bash
make up && make migrate
make signals-once        # fetch everything once and print what was stored
make signals             # run in the foreground; Ctrl+C stops it
make signals-report HOURS=48
```

Inside Docker (for example on Windows with Smart App Control on):

```bash
make up
make docker-migrate
make docker-signals-once           # quick check that NWS answers
make docker-signals                # runs in the background and restarts itself
make logs SERVICE=signals
make docker-signals-report HOURS=48
make docker-signals-stop
```

Metrics are served at `http://localhost:9102/metrics`:

- `signals_runs_total{job,result}`: `ok`, `partial` (some stations failed) or `failed`.
- `signals_station_errors_total{job,station}`: which stations fail.
- `signals_stored_total{job}` and `signals_unchanged_total{job}`.
- `signals_last_success_timestamp{job}`: alert if this gets old.

A heartbeat goes to `sys.heartbeats` every 30 seconds. It says `degraded` while any job's last run had a failing station.

## Acceptance check: 48 hours of data

Leave the service running for 48 hours, with the computer awake, then:

```bash
make docker-signals-report HOURS=48
```

It prints one line per station and product and a final `PASS` or `FAIL`, and exits 1 on failure. A series fails if it has no rows, or a gap longer than 4 hours (forecasts) or 2 hours (observations), counting from the start of the window and up to now.

## When something looks wrong

- **`nws request failed` warnings:** NWS has frequent short outages (500, 503, timeouts). Requests are retried 4 times with backoff; a station that still fails is skipped until the next run, and the other stations carry on.
- **One station keeps failing with `NwsNotFound`:** the station id may be wrong, or NWS moved the forecast gridpoint. The service looks the station up again after a 404 and every 24 hours.
- **HTTP 403:** NWS rejected the User-Agent. Check `NWS_USER_AGENT`.
- **`maxTemperatureLast24Hours` is always null:** a known NWS issue for stations outside the Central time zone. Models should compute daily extremes from the hourly readings, or use the Daily Climate Report.
- **Gaps after the computer slept:** the service catches observations up on the next run (NWS keeps 7 days), but forecasts from the missed time are gone. The report will show the gap.
