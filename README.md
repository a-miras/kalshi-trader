# Kalshi Trader

An event-driven, 24/7 trading system for [Kalshi](https://kalshi.com) prediction markets. It ingests live order books and public weather and economic data, turns them into calibrated probabilities, trades only when the edge survives fees, enforces risk limits through a separate risk engine with a kill switch, and shows everything (trades, P&L, decisions, research) on a live web dashboard.

> **Not financial advice.** This is a personal engineering project. Prediction markets are zero-sum before fees, and most automated strategies lose money. Run it on the demo exchange and in paper mode first, and only trade money you are fully willing to lose.

---

## Table of contents

1. [What it does](#what-it-does)
2. [Architecture](#architecture)
3. [Tech stack](#tech-stack)
4. [Repository layout](#repository-layout)
5. [Getting started](#getting-started)
6. [Configuration](#configuration)
7. [Trading modes and safety](#trading-modes-and-safety)
8. [Core concepts](#core-concepts)
9. [Contracts between services](#contracts-between-services)
10. [Contributor instructions](#contributor-instructions)
11. [Roadmap and work packages](#roadmap-and-work-packages)
12. [Running costs](#running-costs)
13. [Public repo and public dashboard policy](#public-repo-and-public-dashboard-policy)
14. [License](#license)

---

## What it does

- **Streams live market data** from Kalshi over WebSocket (order books, trades, market lifecycle) and keeps a correct local copy of every book.
- **Pulls outside data** on a schedule: NOAA/NWS forecasts and observations, NOAA model data (NBM, GFS, GEFS, HRRR), and economic release calendars.
- **Forecasts probabilities** per market with calibrated models (starting with daily high and low temperatures).
- **Runs LLM research** that summarizes market rules and news and writes a probability with a rationale.
- **Decides with fees in mind:** a strategy trades only when `model probability - price - fee > margin`, and prefers resting (maker) orders.
- **Enforces risk** in a separate service: fractional Kelly sizing, per-market, per-event, per-category and total exposure caps, daily loss and drawdown limits, and a three-layer kill switch.
- **Executes safely:** idempotent orders, an order state machine, Kalshi order-group caps, and reconciliation against the exchange.
- **Learns from results:** stores every prediction, joins it to the settled outcome, tracks Brier score and calibration, and re-fits models with walk-forward validation and shadow testing.
- **Shows everything** on a Next.js dashboard: overview and equity curve, live trades, history, a decision feed (including skipped trades), trending markets, market detail, research notes, strategy performance, and system health.
- **Runs 24/7** in Docker Compose on a small VPS, with health checks, heartbeats, a dead-man switch, backups, metrics, and phone alerts.

Market scope: **weather first**, then **economics** (CPI, jobs, Fed decisions) and **cross-market arbitrage**. Sports markets are intentionally out of scope.

---

## Architecture

```
                 External data            LLM API             Kalshi exchange
            (NWS, NOAA models, econ)   (Claude, tools)     (REST + WebSocket)
                       |                    |                  |        ^
                       v                    v                  v        | orders
               Signal providers      Research worker     Market ingester |
                       |                    |                  |         |
                       v                    v                  v         |
   =============== Redis Streams event bus: prices, signals, predictions, intents, fills =====
            |                  |                                     ^
            v                  v                                     | fills
      Signal engine  --->  Strategy  --->  Risk engine  --->  Execution
      (probability)       (edge after     (limits, Kelly,     (orders, fills,
                           fees, intents)  kill switch, veto)  paper simulator)
            |                  |                |                    |
            v                  v                v                    v
      ======== PostgreSQL + TimescaleDB (system of record) ========  Portfolio service
                       |                                             (positions, P&L,
                       v                                              reconciliation)
                 API backend (FastAPI)  <---->  Dashboard (Next.js)
                                                        Scheduler + watchdog
                                                        (cron jobs, heartbeats)
```

Only the **execution** service ever sends orders to Kalshi, and only after the **risk engine** approves them. Services share no memory: they communicate through events on Redis Streams and through tables in Postgres, so each one can be built, tested, restarted, and replaced on its own.

### Services

| Service | Job | Consumes | Produces |
| --- | --- | --- | --- |
| `ingester` | Live, correct copy of Kalshi markets and order books | Kalshi REST and WebSocket | `book.updated`, `trade.public`, `market.status`; DB snapshots and every book change |
| `signals` | Fetch outside data on a schedule, store it raw with timestamps | NWS, NOAA, econ APIs | `signal.raw`; `raw_signals` rows |
| `research` | LLM reads rules and news, writes probability plus rationale | Market rules, news, signals | `research.note`; `research_notes` rows |
| `engine` | Turn raw data into calibrated probabilities per market | Signals, research, metadata | `prediction`; `predictions` rows |
| `strategy` | Compare probability with price after fees, decide | Predictions, books, positions | `trade.intent`, `decision` (including skips) |
| `risk` | Approve, shrink, or reject intents; own the kill switch | Intents, positions, limits, bot state | `intent.approved` / `intent.rejected` |
| `execution` | Approved intents to orders; track to fills | Approved intents | Kalshi orders; `order.*`, `fill` |
| `portfolio` | Positions, P&L, fees, settlements, reconciliation | Fills, settlements, Kalshi portfolio API | `positions`, `pnl_daily`, alerts |
| `api` | Serve data and live events; guarded controls | Postgres, Redis | REST and WebSocket |
| `dashboard` | UI; kill switch and settings | `api` | Human decisions |
| `scheduler` | Timed jobs; watchdog cancels all orders if heartbeats stop | Clock, heartbeats | Job triggers, alerts |

---

## Tech stack

| Layer | Choice |
| --- | --- |
| Bot services | Python 3.12, asyncio, httpx, websockets, Pydantic v2, uv |
| Modelling | NumPy, SciPy, pandas or Polars, xarray and cfgrib (weather model files), scikit-learn |
| API backend | FastAPI |
| Database | PostgreSQL 16 + TimescaleDB, SQLAlchemy 2.0 (async), Alembic |
| Event bus and cache | Redis Streams |
| Scheduler | APScheduler |
| LLM research | Anthropic Claude API (structured JSON output, tool use) |
| Dashboard | Next.js (React, TypeScript), Tailwind, shadcn/ui, TanStack Query, Lightweight Charts or Recharts |
| Execution gateway v2 (Phase 5) | Rust (tokio, serde), replacing the Python execution service behind the same contracts |
| Packaging and deploy | Docker, Docker Compose, GitHub Actions, GitHub Container Registry |
| Observability | Structured JSON logs, Prometheus, Grafana, Sentry, Uptime Kuma, Discord or Telegram alerts |
| Quality | ruff, mypy (strict), pytest, Hypothesis, testcontainers; ESLint, tsc, Playwright; clippy, cargo test |

Why these: Python has the best data and modelling libraries; TypeScript gives a typed dashboard whose API types are generated from FastAPI's OpenAPI schema; Postgres is the single source of truth for both relational data and time series; Rust is used only where latency and memory safety matter, and only after a working Python version exists to measure against.

---

## Repository layout

```
.
├── services/
│   ├── ingester/        # Kalshi market data replication
│   ├── signals/         # Signal provider plugins (weather, econ)
│   ├── research/        # LLM research worker
│   ├── engine/          # Probability models and calibration
│   ├── strategy/        # Strategy plugins
│   ├── risk/            # Risk engine and kill switch
│   ├── execution/       # Order management, adapters (live, demo, paper, backtest)
│   ├── portfolio/       # Positions, P&L, reconciliation
│   ├── api/             # FastAPI backend
│   └── scheduler/       # Jobs and watchdog
├── gateway-rs/          # Phase 5: Rust execution gateway
├── libs/
│   ├── common/          # Config, logging, money types, event schemas, DB models
│   ├── kalshi_client/   # Signer, REST client, WebSocket manager
│   └── weather/         # Cities, NBM forecasts, final daily highs
├── dashboard/           # Next.js app
├── backtest/            # Replay engine and regression windows
├── migrations/          # Alembic
├── infra/               # docker-compose.yml, Prometheus, Grafana, Caddy
├── docs/
│   ├── design.md        # System design (the long version of this README)
│   ├── adr/             # Architecture decision records
│   └── runbooks/        # What to do when X breaks
├── tests/               # Cross-service integration tests, fake Kalshi server
├── .env.example
├── Makefile
└── README.md
```

---

## Getting started

### Prerequisites

- Docker and Docker Compose
- Python 3.12 and [uv](https://github.com/astral-sh/uv)
- Node.js 20+ and pnpm
- A Kalshi **demo** account and demo API key (demo and production keys are separate)

### First run (demo exchange, paper mode)

```bash
git clone https://github.com/<you>/kalshi-trader.git
cd kalshi-trader
cp .env.example .env            # fill in demo key id and key path; leave MODE=paper
make up                          # starts postgres, redis, all services, dashboard
make migrate                     # applies database migrations
make seed                        # syncs series/events/markets from the demo exchange
open http://localhost:3000       # dashboard
```

Useful targets: `make test`, `make lint`, `make typecheck`, `make backtest WINDOW=2026-01`, `make logs SERVICE=execution`, `make kill` (trips the kill switch and cancels all orders).

---

## Configuration

All configuration comes from environment variables (validated by `pydantic-settings` in `libs/common`). Secrets never live in the repo.

| Variable | Example | Notes |
| --- | --- | --- |
| `MODE` | `paper` | `backtest`, `demo`, `paper`, or `live` |
| `KALSHI_ENV` | `demo` | `demo` or `prod`; selects base URLs |
| `KALSHI_KEY_ID` | | API key id |
| `KALSHI_PRIVATE_KEY_PATH` | `/run/secrets/kalshi.pem` | Mounted file, never committed |
| `INGESTER_KALSHI_*` | see `.env.example` | Optional: record production prices with a separate read-only key (ADR 0009) |
| `DATABASE_URL` | `postgresql+asyncpg://...` | |
| `REDIS_URL` | `redis://redis:6379/0` | |
| `ANTHROPIC_API_KEY` | | Research worker only |
| `LLM_DAILY_BUDGET_USD` | `1.50` | Hard cap enforced in code |
| `NWS_USER_AGENT` | `kalshi-trader (contact)` | Required by api.weather.gov |
| `ALERT_WEBHOOK_URL` | | Discord or Telegram |
| `DASHBOARD_PUBLIC_DEMO` | `false` | Read-only public mode, see policy below |
| `RISK_*` | see `libs/common/src/common/config.py` | Limits; defaults below |

Kalshi endpoints (from the official docs):

| Environment | REST | WebSocket |
| --- | --- | --- |
| Demo | `https://external-api.demo.kalshi.co/trade-api/v2` | `wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2` |
| Production | `https://external-api.kalshi.com/trade-api/v2` | `wss://external-api-ws.kalshi.com/trade-api/ws/v2` |

---

## Trading modes and safety

| Mode | Market data | Orders | Use |
| --- | --- | --- | --- |
| `backtest` | Recorded data replayed by timestamp | Simulated fills with fees | Evaluate strategies on history |
| `demo` | Kalshi demo exchange | Real orders on demo | Prove the integration |
| `paper` | Live production prices | Simulated fills against the live book | Prove the strategy, no money |
| `live` | Live production prices | Real orders | Small limits only |

The same strategy, risk, and portfolio code runs in every mode; only the market-data source and the execution adapter change.

**Default risk limits** (all configurable; the risk engine fails closed):

| Limit | Default |
| --- | --- |
| Max cost per order | $10 |
| Max exposure per market | $25 |
| Max exposure per event | $50 |
| Max exposure per category | 40% of bankroll |
| Max total open exposure | 70% of bankroll |
| Max daily loss | 5% of bankroll (trips kill switch until next day) |
| Max drawdown from peak | 20% (stops trading until manual review) |
| Max orders per minute | 30 |
| Min edge after fees | 3 cents |
| Extra margin for prices under 10 cents | +3 cents |
| Data freshness | Book under 5 s old; model inputs within their declared max age |
| Kelly fraction | 0.25 of full Kelly, then capped by the limits above |

**Kill switch, three layers:** (1) `bot_state.trading_enabled = false` checked by every service, set by the risk engine on any breach or by the dashboard button, which also calls Cancel All Orders; (2) Kalshi order groups with contract limits; (3) a watchdog that cancels all orders if the execution or risk heartbeat is stale for 60 seconds.

**Going live checklist:** 7+ days of unattended paper trading with zero reconciliation mismatches, a calibration chart with 200+ settled predictions, every risk limit covered by tests, and a manual `MODE=live` change with a production key mounted.

---

## Core concepts

- **Contracts** pay $1.00 if YES and $0 if NO, so a price of 37 cents means a 37% implied probability. Kalshi's order book shows bids only; a YES ask equals 100 minus the best NO bid.
- **Hierarchy:** series (recurring template) → event (one instance, often a set of mutually exclusive brackets) → market (one yes/no contract, identified by a ticker).
- **Fees** (Kalshi fee schedule effective July 7, 2026): taker fee = round up(0.07 × C × P × (1 − P)); maker fee = round up(0.0175 × M × C × P × (1 − P)), where M is a per-series maker multiplier that is 0 for most series. Fees peak at 50 cents.
- **Edge** = model probability − price − fee. Trade only when edge exceeds a margin.
- **Kelly fraction** for buying YES at price P with probability p: f* = (p − P) / (1 − P). Use a fraction of it.
- **Calibration:** "70%" predictions should happen about 70% of the time. Tracked with Brier score and reliability charts.
- **Weather settlement:** daily high markets settle on The Weather Company's final number for the named station and day, in local standard time (ADR 0011). Kalshi switched from the NWS Daily Climate Report in 2026. Model the exact settled quantity.

The full explanation of every component, with a beginner's glossary, is in [`docs/design.md`](docs/design.md).

---

## Contracts between services

These are fixed in Phase 0 (WP0.2, WP0.3) and are what parallel work packages code against. Changing them requires an ADR in `docs/adr/` and updates to every consumer.

### Event envelope (Redis Streams)

```json
{
  "id": "uuid",
  "type": "prediction",
  "ts": "2026-12-01T11:00:00.123Z",
  "source": "engine",
  "mode": "paper",
  "correlation_id": "uuid",
  "payload": { }
}
```

Streams: `md.books`, `md.trades`, `md.status`, `sig.raw`, `sig.research`, `model.predictions`, `strat.intents`, `strat.decisions`, `risk.approved`, `risk.rejected`, `exec.orders`, `exec.fills`, `portfolio.positions`, `sys.heartbeats`, `sys.alerts`.

Payload schemas live in `libs/common/events.py` as Pydantic models and are exported as JSON Schema to `docs/events/`.

### Database tables

`series`, `events`, `markets`, `orderbook_snapshots` (hypertable), `orderbook_deltas` (hypertable), `trades_public` (hypertable), `raw_signals` (hypertable), `predictions`, `research_notes`, `decisions`, `orders`, `fills`, `positions`, `settlements`, `pnl_daily`, `model_versions`, `bot_state`, `audit_log`.

Money is stored as integer cents or fixed-point decimals, never floats. Contract counts are exact decimals with 2 places, because Kalshi allows fractional contracts (ADR 0004). Every row that came from the outside world stores both the time it was fetched and the time it was valid for, so backtests are point-in-time correct.

### Plugin interfaces

```python
class SignalProvider(Protocol):
    name: str
    schedule: str                      # cron expression
    async def fetch(self, now: datetime) -> list[RawSignal]: ...

class Model(Protocol):
    name: str
    version: str
    def predict(self, market: Market, signals: SignalView, now: datetime) -> Prediction | None: ...

class Strategy(Protocol):
    name: str
    def on_prediction(self, p: Prediction, book: Book, pos: Position) -> list[Intent | Decision]: ...
    def on_book(self, book: Book, pos: Position) -> list[Intent | Decision]: ...
```

Strategies are pure: no I/O, no clock reads (time comes in as data). That is what lets the same code run in backtest and live.

---

## Contributor instructions

Work is split into the work packages below, which can be done in parallel. Every contributor should follow these rules.

### How to work

1. Pick one work package (WP) whose dependencies are merged. Read this README, `docs/design.md`, and any ADRs touching your area.
2. Create a branch named `wp/<id>-<short-name>` (for example `wp/1.5-risk-engine`).
3. Build only what the WP describes. If you need a change to a shared contract (events, tables, plugin interfaces), stop and write an ADR proposal instead of changing it silently.
4. Meet the WP's acceptance test, plus the definition of done below.
5. Open a pull request titled `WP<id>: <name>` with a summary, how it was tested, and anything left for later.

### Definition of done

- `make lint typecheck test` passes (ruff, mypy strict, pytest; ESLint and tsc for the dashboard; clippy and cargo test for Rust).
- New logic has unit tests; anything touching money, risk, or orders also has property or integration tests.
- Public functions and modules have docstrings; non-obvious decisions get an ADR.
- Structured logging with correlation ids; new metrics registered with Prometheus.
- `docs/design.md` or a runbook is updated if behaviour changed.

### Hard rules

- **Never commit secrets** (API keys, `.pem` files, `.env`). Use `.env.example` with placeholders.
- **Never weaken a risk check** or raise a default limit in the same change as new strategy code. Risk changes are their own PR with tests.
- **Never place orders on production** from tests, scripts, or CI. CI may use the demo exchange only.
- **Never make strategy code do I/O.** Pass data in.
- **Never use floats for money.**
- **Never skip, disable, or loosen a test** to make CI pass.
- **Commit messages, PR descriptions, code comments, and docs must not include `Co-authored-by` trailers or any AI or Anthropic attribution.** Write them as normal project history.
- Keep the Kalshi client current: the V2 order endpoints use fixed-point dollar prices, and the legacy `/portfolio/orders` write endpoints return 410 Gone. Check the API changelog before changing the client.

### Parallelism

After Phase 0 merges, these can run at the same time because they only meet through the contracts above: WP1.1, WP1.2, WP1.4, WP1.5, WP1.8, WP1.10. WP1.3 follows WP1.2; WP1.6 follows WP1.5; WP1.7 follows WP1.6; WP1.9 follows WP1.8.

---

## Roadmap and work packages

Seven phases. Each ends in a gate that must pass before the next phase starts.

| Phase | Focus | Gate |
| --- | --- | --- |
| 0 | Foundations | Place and cancel an order on demo from a script; CI green |
| 1 | Weather MVP in paper mode | 7 days unattended in paper mode, zero reconciliation mismatches, calibration chart exists |
| 2 | Live at small size, research, backtesting | 200+ trades; Brier score better than the market's own prices on the same markets |
| 3 | Economics markets and more strategies | Each new strategy profitable on paper after fees before it gets live limits |
| 4 | Advanced forecasting and the learning loop | Shadow model beats the live model for 4 weeks |
| 5 | Market making, portfolio optimization, Rust gateway | Rust gateway matches Python behaviour in replay with a measured latency gain |
| 6 | Platform and polish | Public demo dashboard, write-up, demo video |

### Phase 0: Foundations

| WP | Work package | Depends on | Acceptance test |
| --- | --- | --- | --- |
| 0.1 | Monorepo skeleton, Docker Compose (Postgres + TimescaleDB, Redis), uv, ruff, mypy, pytest, Makefile, GitHub Actions | none | `make up` works; CI runs lint, typecheck, tests |
| 0.2 | `libs/common`: settings, logging, money types, event envelope and payload schemas, plugin protocols | 0.1 | Schemas exported to JSON Schema; unit tests for money math |
| 0.3 | Database schema and Alembic migrations for all tables | 0.1 | Migrate up and down on a clean DB in CI |
| 0.4 | `libs/kalshi_client`: RSA-PSS / Ed25519 signer, REST client with token bucket and backoff on 429, typed models, WebSocket manager with snapshot/delta handling and resubscribe | 0.2 | Signing test vector passes; demo place-and-cancel script works; reconnect test against fake server |

### Phase 1: Weather MVP (paper mode)

| WP | Work package | Depends on | Acceptance test |
| --- | --- | --- | --- |
| 1.1 | Ingester: sync series/events/markets; stream books, trades, lifecycle; persist snapshots | 0.3, 0.4 | Local books match REST snapshots over 1 hour; survives forced disconnects and gaps |
| 1.2 | Signal framework and NWS provider (gridpoint forecasts, hourly forecasts, station observations); raw storage with fetch and valid times | 0.3 | 48 hours of stored raw data for configured stations |
| 1.3 | Weather model v1 on NBM station forecasts (ADR 0011): per-station error distribution by lead time and season from history; bracket probabilities from one distribution | 1.2 | Probabilities per event sum to 1; backtested Brier score reported |
| 1.4 | Strategy framework and fair-value strategy with exact fee model; decisions logged for skips | 0.2 | Unit tests with fixture books cover take, make, and skip paths |
| 1.5 | Risk engine: all limits, Kelly sizing, kill switch flag, fail-closed behaviour | 0.2, 0.3 | Each limit has a passing and a failing test; property tests on sizing |
| 1.6 | Execution: intent to order, client order ids, order state machine, fill handling, paper fill simulator, cancel-all, order groups | 0.4, 1.5 | Demo lifecycle test; no duplicate orders under injected timeouts |
| 1.7 | Portfolio: positions, realized and unrealized P&L, fees, settlements, reconciliation job | 1.6 | Reconciliation passes on demo; P&L matches Kalshi fills to the cent |
| 1.8 | API backend: REST for core tables, WebSocket event stream, single-user auth, kill switch and settings endpoints with audit log | 0.3 | OpenAPI schema generated; every route requires auth except health |
| 1.9 | Dashboard v1: overview, live trades, history, settings, kill switch | 1.8 | Shows live paper trades end to end; types generated from OpenAPI |
| 1.10 | Scheduler and watchdog; VPS deployment with Caddy, restart policies, nightly backups, heartbeats | 0.1 | Survives reboot; backup restore tested; watchdog cancels orders in a drill |

### Phase 2: Live at small size

| WP | Work package | Depends on | Acceptance test |
| --- | --- | --- | --- |
| 2.1 | Backtester: event-replay engine reusing strategy, risk, and portfolio code; walk-forward splits | 1.4, 1.5, 1.7 | Regression window results checked in; rerun is deterministic |
| 2.2 | LLM research worker: rules summary, structured settlement spec, news, probability with rationale, daily budget cap | 0.3 | Notes appear on dashboard; budget cap enforced in tests |
| 2.3 | Dashboard v2: decision feed, markets and trending scanner, market detail with chart overlays, research page | 1.9, 2.2 | Event shows in UI within 1 second |
| 2.4 | Observability: Prometheus metrics, Grafana dashboards, Sentry, Uptime Kuma, alert rules to Discord or Telegram | 1.10 | A test alert fires for each rule |
| 2.5 | Learning loop v1: nightly Brier and calibration by strategy, city, lead time; strategy performance page | 1.7, 1.9 | Calibration chart matches a hand-computed example |
| 2.6 | Live mode switch with checklist enforcement and order-group caps | 1.7 | Minimum-size live trade reconciles |

### Phase 3: Economics and more strategies

| WP | Work package | Depends on | Acceptance test |
| --- | --- | --- | --- |
| 3.1 | Economics providers: release calendars, FRED series, nowcasts | 1.2 | Calendar and nowcast data stored point-in-time |
| 3.2 | Economics models: CPI, jobs, Fed decision probabilities from nowcasts and futures-implied odds | 3.1 | Backtested Brier score per series |
| 3.3 | Release-time trader: pre-computed orders, low-latency fetch at release time | 3.2, 1.6 | Paper test across 3 releases with measured reaction time |
| 3.4 | Arbitrage scanner: bracket sums, YES + NO asks below $1, after fees | 1.1 | Scanner reports opportunities on recorded data; no false positives in tests |
| 3.5 | Exit logic: re-evaluate open positions on new predictions and sell when edge flips | 1.4 | Unit tests and a backtest comparison vs hold-to-settlement |

### Phase 4: Advanced forecasting and learning

| WP | Work package | Depends on | Acceptance test |
| --- | --- | --- | --- |
| 4.1 | NOAA model data pipeline: GFS/GEFS, HRRR from AWS open data; extract station points (NBM came with WP1.3) | 1.2 | 90 days of history extracted for configured stations |
| 4.2 | EMOS / nonhomogeneous Gaussian regression per station, fit by CRPS, multi-model blend weights by lead time | 4.1 | Beats weather model v1 on CRPS and Brier in walk-forward test |
| 4.3 | Intraday nowcasting from hourly METAR observations (running max truncation, time-of-day model) | 1.2 | Day-of Brier better than morning forecast alone |
| 4.4 | Calibration layer (isotonic or Platt) and model registry with versioned artifacts | 2.5 | Every prediction records model version; reliability improves on holdout |
| 4.5 | Shadow mode: run candidate models alongside live, record would-be trades; promotion workflow | 4.4 | Dashboard compares shadow vs live; promotion requires gate |
| 4.6 | Drift detection and alerts on live vs backtest calibration | 4.4, 2.4 | Alert fires on synthetic drift |

### Phase 5: Market making, portfolio optimization, Rust gateway

| WP | Work package | Depends on | Acceptance test |
| --- | --- | --- | --- |
| 5.1 | Maker-first execution with repricing ladder; fill-rate and adverse-selection metrics | 1.6 | Metrics on dashboard; paper comparison vs taker-only |
| 5.2 | Inventory-aware market maker (Avellaneda-Stoikov style), widening before scheduled news | 5.1 | Paper run with inventory staying within limits |
| 5.3 | Correlation-aware sizing and event-level portfolio optimization (expected log growth across brackets) | 2.1 | Backtest shows lower drawdown at equal or better return |
| 5.4 | Rust execution gateway: same contracts as the Python service, order book engine, order state machine | 1.6 | Replay of recorded days produces identical orders; latency benchmark published in `docs/` |

### Phase 6: Platform and polish

| WP | Work package | Depends on | Acceptance test |
| --- | --- | --- | --- |
| 6.1 | Public read-only demo dashboard (see policy below) | 2.3 | No balances, keys, or controls reachable in public mode; security review done |
| 6.2 | Daily LLM trade review and anomaly explanations on the dashboard | 2.2 | Report generated nightly within budget |
| 6.3 | Write-up in `docs/`: architecture, results, lessons; demo video; screenshots in this README | all | Published |

---

## Running costs

| Setup | Includes | About per month |
| --- | --- | --- |
| Lean | $12 VPS, free NOAA/NWS data, Haiku-only research, backups | $17 |
| Recommended | $24 VPS, free NOAA/NWS data, Haiku triage plus batched Sonnet research, backups, domain | $45 |

Free: Kalshi API (trading fees apply per fill), NWS API, NOAA model data on AWS Open Data, FRED (free key), GitHub and Actions, Grafana Cloud and Sentry free tiers. LLM spend is capped in code by `LLM_DAILY_BUDGET_USD`. Your trading bankroll is separate.

---

## Public repo and public dashboard policy

The repository is public. To keep it safe:

- Secrets are loaded only from environment variables or mounted files; `.gitignore` covers `.env`, `*.pem`, and `secrets/`. CI runs secret scanning.
- The **control dashboard** (kill switch, settings, balances, live positions) runs privately behind login, or behind Cloudflare Access with no open ports.
- The **public demo dashboard** (`DASHBOARD_PUBLIC_DEMO=true`) is a separate, read-only deployment that shows the paper-trading account only: equity curve, decision feed, calibration charts, research notes, and system health. It never shows real-money balances or positions and exposes no write endpoints.
- Screenshots and results in this README come from paper or demo trading.

---

## License

MIT. See `LICENSE`.
