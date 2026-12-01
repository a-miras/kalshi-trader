# 0004. Fractional contract counts

- Status: Accepted
- Date: 2026-12-01

## Context

Kalshi allows fractional contracts. The API sends every count as a fixed-point string with 2 decimal places, such as `"136.00"` or `"3.50"`, in order books, public trades, fills and orders.

The WP0.2 events and WP0.3 tables used whole-number `int` counts. ADR 0003 left this open for WP1.1: the ingester can't turn a book level of `3.50` into an `int` without changing it. Rounding would make our copy of the book differ from Kalshi's, and WP1.1's acceptance test is that local books match Kalshi's REST snapshots.

The two options were:

- (a) store exact decimal counts in the events and tables;
- (b) keep whole contracts and round fractional book levels.

## Decision

Option (a). Counts are exact decimals everywhere data comes from the exchange. The bot's own orders stay whole for now.

- **New value type `Count`** in `common.money`. It's a fixed-point decimal with exactly 2 places (Kalshi's count precision), built on the same base as `Money` and `Price`:
  - construction is exact, and an input with more than 2 places is rejected, never rounded;
  - floats and bools are refused;
  - it serializes to JSON as a string (`"3.50"`), and `to_kalshi()` gives Kalshi's format;
  - it's signed, so it can also hold a net position.
- **Event fields** (`common.events`) use annotated `Count` types:
  - `PositiveCount`: `PriceLevel.count`, `PublicTrade.count`, `OrderUpdate.count`, `Fill.count`.
  - `NonNegativeCount`: `OrderUpdate.filled_count`, `OrderUpdate.remaining_count`. A fractional counterparty can partly fill a whole-contract order, so fills may be fractional even if our orders aren't.
  - `PositiveWholeCount`: `Intent.count`, `IntentApproved.approved_count`. Strategies and the risk engine size orders in whole contracts for now. That keeps sizing, the order-group contract limits and the "max cost per order" check simple. Allowing fractional orders later means relaxing this validator in a new ADR; no schema change is needed.
  - `Count` (signed): `Position.position`.
- **Database:** every count column becomes `NUMERIC(12,2)` through `CountType`, which reads back as `Count` and rejects ints and floats on write. Migration `0002` converts:
  - `trades_public.count`, `fills.count`, `positions.position`;
  - `orders.count`, `orders.filled_count`, `orders.remaining_count`;
  - `settlements.yes_count`, `settlements.no_count`, `decisions.risk_approved_count`.

  Its downgrade refuses to run if any stored count has a fractional part. Book levels in `orderbook_snapshots` are JSON and now store counts as exact strings.
- **Cost math:** `Price.cost(count)` and `Money * count` accept `Count`. The result is exact. On whole-cent prices it always fits in `Money`'s 4 places. A sub-penny price times a fractional count can need 6 places, and then it raises instead of rounding, so the caller rounds explicitly with `Money.quantize`.
- **Comparisons stay strict:** `Count(0) == 0` is `False`, as for `Money`. Use `is_zero()`, `is_positive()` and similar helpers.

## Consequences

- Our book copies, trade tape, fills and positions match Kalshi to the hundredth of a contract.
- Producers construct counts as `Count("3.50")` or `Count(10)`. Bare ints no longer type-check, and Pydantic still accepts the Kalshi strings.
- The JSON Schemas in `docs/events/` describe counts as decimal strings. Any consumer outside Python, like the dashboard or the Rust gateway, must treat them as decimal strings, not floats.
- WP1.5 (risk) and WP1.7 (portfolio) must use `Count` arithmetic for exposure and P&L, and must handle positions that aren't whole numbers.
- This resolves the open question in ADR 0003.
