# 0002. Database schema design

- Status: Accepted
- Date: 2026-11-30

## Context

WP0.3 fixes the 17 tables listed in the README ("Database tables"). These tables, along with the event schemas from WP0.2, are the contracts that Phase 1 work packages build against in parallel. Several choices aren't spelled out in the README and are recorded here.

## Decision

- **Tables mirror events.** Every stored event (`Book`, `PublicTrade`, `RawSignal`, `Prediction`, `ResearchNote`, `Decision`, `OrderUpdate`, `Fill`, `Position`) has a table with a column for each payload field. A test enforces this. `Heartbeat` and `Alert` aren't stored: they're live signals.
- **Intents live on `decisions`.** The README lists no `intents` table.
  - A trade decision stores its `trade.intent` payload in `decisions.intent` (JSONB), with a unique `decisions.intent_id`.
  - The risk engine records its verdict on the same row: `risk_verdict`, `risk_approved_count`, `risk_reasons`, `risk_decided_at`.
  - `orders.intent_id` references `decisions.intent_id`, so every order traces back to the decision that caused it.

  The dashboard's decision feed (trades, skips, approvals, rejections) then reads one table.
- **`mode` on trading data.** `predictions`, `decisions`, `orders`, `fills`, `positions`, `settlements`, `pnl_daily`, `bot_state` and `audit_log` carry `mode`, so backtest, demo, paper and live data never mix. The public demo dashboard filters to `paper`.
- **`correlation_id` from the envelope** is stored on predictions, decisions, orders, fills, research notes and the audit log, so one decision can be traced end to end.
- **Exact numbers:** `NUMERIC(14,4)` for money, and `NUMERIC(5,4)` plus `CHECK (… BETWEEN 0 AND 1)` for every price and probability column (ADR 0001).
  - Column types convert to and from `Money`, `Price` and `Probability`, and reject floats at runtime. SQLAlchemy model constructors aren't type-checked by mypy, so this runtime guard is the protection there.
- **`timestamptz` everywhere,** and naive datetimes are rejected. Outside-world rows keep both fetch time and validity time (`raw_signals.fetched_at` / `valid_from` / `valid_to`, and `received_ts` / `exchange_ts` on market data).
- **Enums as text plus CHECK,** not native Postgres ENUM types. Adding a value later is a constraint change, not an `ALTER TYPE`.
- **Hypertables:**
  - `orderbook_snapshots` (by `received_ts`, 1-day chunks);
  - `trades_public` (by `exchange_ts`, 7 days);
  - `raw_signals` (by `fetched_at`, 7 days).

  Their primary keys include the time column, as TimescaleDB requires. Default indexes are off, and the time indexes are declared on the models, so models and migrations match exactly. Compression and retention policies are left to a later operations WP.
- **Kill switch fails closed.** Migration 0001 inserts one `bot_state` row per mode with `trading_enabled = false`. Trading must be switched on deliberately.
- **`audit_log` is append-only.** Database triggers reject UPDATE, DELETE and TRUNCATE.
- **Stable constraint names** come from a naming convention (`ck_<table>_<name>`, `fk_…`, `ix_…`, `uq_…`), so later migrations can refer to them.
- **Migrations use plain SQLAlchemy types,** not application types, so old migrations keep working as the code changes. Tests check that:
  - autogenerate finds no difference,
  - every constraint in a migrated database equals the constraints the models produce,
  - each migration steps up and down cleanly.

## Consequences

- Each Phase 1 service writes to a known table with a known shape. Schema changes go through a new migration, plus an ADR when a contract changes.
- Updating a decision row with the risk verdict means `decisions` is not append-only, unlike `audit_log`. Control actions that need an immutable trail must also write to `audit_log`.
- Hypertables can't be referenced by foreign keys from other tables. Nothing needs to reference them today.
