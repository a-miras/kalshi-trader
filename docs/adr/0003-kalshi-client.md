# 0003. Kalshi client design

- Status: Accepted (with one open question, below)
- Date: 2026-11-30

## Context

WP0.4 builds `libs/kalshi_client`. Kalshi's API changed a lot in 2026 (see the API changelog):

- New V2 order endpoints, with the legacy `/portfolio/orders` writes returning `410 Gone`.
- Fixed-point dollar prices.
- Fixed-point, fractional contract counts.
- Ed25519 API keys alongside RSA.
- New WebSocket order book fields (`yes_dollars_fp`, `delta_fp`, `clock`).

## Decision

- **Signing:** `timestamp_ms + METHOD + path`, with the path from `/trade-api/...` and no query string.
  - Ed25519 or RSA-PSS (SHA-256, MGF1-SHA256, salt = 32), detected from the key file.
  - Test vectors are deterministic without committing a private key: the RFC 8032 public test key for Ed25519, and a public key plus a fixed signature for RSA-PSS.
- **Orders use only the V2 endpoints:**
  - `POST /portfolio/events/orders` and `DELETE /portfolio/events/orders/{id}`.
  - V2 quotes the YES leg (`side: bid` buys YES, `ask` sells YES). Our `(side, action, price)` maps to it in `build_order_request`, and buying NO at `q` becomes an ask on YES at `1 − q`.
- **Exact numbers:**
  - Prices parse into `common.money.Price`.
  - Dollar amounts stay exact `Decimal`, because portfolio fields can have 6 places; convert to `Money` explicitly.
  - Counts are `Decimal` at 2 places.
  - Floats are rejected everywhere.
- **Forward compatibility:** API response models ignore unknown fields, unlike our strict internal events. Kalshi adds fields often.
- **Rate limiting:**
  - Client-side token buckets per Kalshi's model: read and write budgets per tier (Basic by default), 10 tokens per call, 2 for cancel and get-order, plus a separate balance bucket.
  - 429 is always retried with exponential backoff and jitter, honouring `X-RateLimit-Reset`.
  - 5xx and transport errors are retried only for safe requests. Order creation is never blindly retried, because its outcome may be unknown. Callers look it up by `client_order_id`; duplicate-proof execution belongs to WP1.6.
- **WebSocket:**
  - Subscribes to `orderbook_delta` with `use_yes_price=false` pinned, so NO prices stay in NO terms if Kalshi flips the default.
  - Checks `seq` per subscription. On a gap it marks books unsynced, sends `update_subscription`/`get_snapshot`, and ignores deltas until the snapshot arrives; if none arrives within `resync_timeout`, it reconnects.
  - On disconnect it reconnects with backoff, re-signs and resubscribes.
  - Auth failures raise instead of retrying forever.
- **Fakes:** the fake WebSocket and REST servers live in `tests/fake_kalshi/`, so later services (ingester, execution) can reuse them.

## Open question for WP1.1 / WP1.6

Kalshi now allows fractional contract counts (for example `"3.50"`). The WP0.2 event contracts (`PriceLevel.count`, `Intent.count`, `Fill.count`, …) and the WP0.3 tables use whole-number `int` counts. The client keeps Kalshi's exact `Decimal` counts and doesn't convert them.

Before the ingester (WP1.1) turns WebSocket books into `Book` events, a follow-up ADR must decide between:

- (a) moving contract counts to fixed-point decimals in the events and tables, or
- (b) keeping whole contracts and defining how fractional book levels are represented.

Per CLAUDE.md, the shared contracts aren't changed silently in this WP.

## Consequences

- Services talk to Kalshi only through this client, so API changes are absorbed in one place.
- The order-count mismatch above must be settled before Phase 1 code stores live book data.
