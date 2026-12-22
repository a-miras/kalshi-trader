# 0010. Portfolio behaviour

- Status: Accepted
- Date: 2026-12-22

## Context

The README asks for positions, realized and unrealized P&L, fees, settlements and a reconciliation job. ADR 0006 needs an account value at least once a minute, and ADR 0008 says to read the `fills` table. Neither says what the columns mean, how open contracts are valued, when a market settles, or what a mismatch does. No event schema, table or risk limit changes.

## Decision

**Everything is recomputed from all fills,** at every refresh (30 seconds, and when a fill is published). There are no running totals to go wrong. A repeated event does nothing, and a late fill is simply included.

**Netting and cost.** One signed count per market, as on Kalshi. Buying NO while holding YES closes the YES first. Cost is the average cost.

**What the columns mean:**

| Column | Meaning |
| --- | --- |
| `realized_pnl`, everywhere | Before fees. Fees have their own column |
| `positions.*` | One row per market ever traded. A settled market is flat |
| `positions.as_of` | Time of the newest fill included, also after settlement (ADR 0006) |
| `settlements.fees`, `.realized_pnl` | For the market's whole life |
| `pnl_daily.realized_pnl`, `.unrealized_pnl`, `.fees`, `.trade_count` | That day's change, so the days add up to the totals |
| `pnl_daily.starting_equity` | Where the last recorded day ended |

`ending_equity = starting_equity + realized_pnl + unrealized_pnl - fees` holds for every row. `trade_count` counts fills. Days are UTC.

**Starting cash.** Paper mode uses `PORTFOLIO_PAPER_STARTING_CASH` ($1,000). Demo mode uses Kalshi's balance, with the effect of our own saved fills undone. It is an `audit_log` entry (`portfolio.starting_cash`) from the first run. The service refuses to start if the paper setting changes later.

**Open contracts are worth the best bid** for the side held, or nothing if nobody bids. A completely empty book is ignored. Books from after the close are ignored too: the last price from before it counts until the result is final. If no price was ever seen, a position counts at cost and the heartbeat says so.

**Settlement** happens only when Kalshi's market status is `finalized`. The service asks Kalshi's REST API about each held market that has stopped trading, on the exchange the prices come from. It can't rely on `market.status`: the ingester drops an event once it is no longer open, and weather results come hours later. The result is Kalshi's own, whatever source Kalshi uses.

**Reconciliation,** every minute:

- *Always:* each order's `filled_count` equals its fills, and profit equals money in and out, worked out without average costs.
- *Demo:* recent fills match Kalshi's exactly. Contracts, fees, results and payouts match to the cent. Trades placed by hand in other markets are ignored.

**A mismatch stops buying.** Until a first check passes, and after two failed checks in a row, `pnl_daily` isn't updated and an alert is sent. The risk engine rejects buys once the figures are 5 minutes old. Positions are still saved, and sells still work. It recovers by itself when a check passes. Not reaching Kalshi isn't a mismatch.

**The risk engine's lock.** A refresh takes the same advisory lock as a risk decision. The risk engine reads positions, then the fills newer than them. A refresh between those reads would hide a fill from its exposure.

**`MODE=live` is refused** until WP2.6.

## Consequences

- The dashboard's "P&L today" is `ending_equity - starting_equity`. It used to leave out fees.
- **Unusual settlements** (Kalshi's `scalar` result, or a payout other than $0 or $1) don't fit `settlements.result`. The service sends an alert and leaves the position open at its last price. In demo mode that also stops buying, because Kalshi no longer lists the position. Recording them needs a table change and its own ADR.
- Demo deposits and trades placed by hand aren't in the account value. Trading by hand in a market the bot trades shows up as a mismatch.
- `markets.result` still isn't filled in for markets whose event closed before the result came. The learning loop (WP2.5) will need it, so the ingester should be fixed first.
- Each refresh reads every fill. That is fine for tens of thousands of fills. Beyond that, settled markets could be summed up once.
- The backtester (WP2.1) can use `portfolio.ledger` directly: it has no I/O and no clock.
