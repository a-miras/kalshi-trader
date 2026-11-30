# 0001. Money, price and probability representation

- Status: Accepted
- Date: 2026-11-30

## Context

The README forbids floats for money. Binary floats can't represent most decimal fractions exactly, so P&L, fees and exposure drift away from what Kalshi reports. Kalshi's V2 API uses fixed-point dollar strings with four decimal places (for example `"0.5600"`), and fees are computed as `round up(rate × C × P × (1 − P))` to the cent. Every service, the database (WP0.3), the dashboard and the future Rust gateway must agree on one representation.

## Decision

- `common.money` defines three immutable types backed by `decimal.Decimal` at exactly 4 decimal places:
  - `Money`: a signed dollar amount.
  - `Price`: a contract price in `[0, 1]` dollars.
  - `Probability`: a probability in `[0, 1]`.
- Construction is exact:
  - Floats and bools are rejected.
  - Inputs with more than 4 decimal places are rejected rather than rounded.
  - Results of formulas go through explicit rounding: `Money.ceil_to_cent`, `Money.floor_to_cent`, `Money.quantize`.
- Arithmetic is restricted to operations that make sense: `Money ± Money` and `Money × int`. Types don't mix: `Money + Price` is an error. Use `Price.as_money()` or `Price.cost(count)`.
- On the wire (event JSON, API), all three serialize as decimal strings. JSON Schema describes them as `string` with a pattern. JSON numbers are rejected on input.
- Probabilities are the one place a float may enter, through `Probability.from_float`, which rounds half-even to 4 places. This lets numeric model code use NumPy floats internally.
- Contract counts are plain `int`.
- The database (WP0.3) stores these as `NUMERIC(…, 4)` or integer cents, never `float`/`double precision`.

## Consequences

- P&L and fee math reproduce Kalshi's numbers to the cent, and code that would silently lose precision fails loudly.
- Rounding is explicit, so a reviewer can see where it happens.
- Consumers in other languages must parse decimal strings instead of numbers. TypeScript should keep them as strings or use a decimal library, and Rust should use a fixed-point or decimal type.
- If Kalshi ever quotes beyond 4 decimal places, `DECIMAL_PLACES` and this ADR must change together, and the schemas must be re-exported.
