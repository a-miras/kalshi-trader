# 0006. Risk engine behaviour

- Status: Accepted
- Date: 2026-12-22

## Context

The README lists the risk limits and says the engine fails closed. It doesn't say what counts as exposure, where the bankroll comes from, or what "until manual review" means once trading is back on. WP1.4, WP1.6 and WP1.7 build against these answers. No event schema or table changes.

## Decision

- **Rules are pure.** `risk.rules.evaluate(intent, state, limits)` has no I/O and no clock, so the backtester can call it directly.
- **One transaction per decision.** The engine takes an advisory lock per mode, loads the state, judges, and saves the verdict on the `decisions` row. The event is published after the commit, and the bus entry is acknowledged after that. A redelivered intent gets its saved verdict again, with the original time.
- **Exposure** is contract cost without fees: open positions, the unfilled part of working buy orders, approvals without an order (for 10 minutes), and buy fills newer than the position row. The fee estimate of the new order is added on top. Buying the opposite side counts as more exposure, never less.
- **Bankroll** is the newest `pnl_daily` row for the mode. It must be for today (UTC) and at most 5 minutes old. Otherwise buys are rejected.
- **Edge and Kelly are recomputed** from the stored prediction and the README's fee formulas. The lower of our edge and the strategy's is used. Doubtful fee data is read as the higher fee, and flat-fee series are rejected.
- **Kelly is a target for the whole position,** so contracts already held or being bought on that side are subtracted.
- **Sells** skip the bankroll, Kelly, exposure and edge checks, because they reduce risk. They can't exceed what is held, and they need trading on, a fresh book and room in the order rate.
- **Daily loss** (`starting_equity - ending_equity`) trips the kill switch. The engine turns trading back on the next UTC day, but only if it was the last to change the switch and no limit is breached.
- **Drawdown** trips the kill switch until someone resumes trading. Drawdown is then measured from the equity at that moment, or it would trip again at once. That baseline, and each new high at least 1% above it, is an `audit_log` entry (`risk.drawdown_baseline`). The all-time peak is used again once it is beaten.
- **Consumer group** (left open by ADR 0005): group `risk` on `strat.intents`, starting from the oldest entry. Intents older than 30 seconds are rejected.

## Consequences

What other services must do:

- **Strategy (WP1.4)** commits the `decisions` row, and the `predictions` row it names, before publishing the intent. An intent without them is rejected.
- **Execution (WP1.6)** treats `intent_id` as the idempotency key, because an approval can be delivered twice. It ignores approvals older than 5 minutes by the envelope's `ts`, writes an order's fill and `filled_count` in one transaction, and cancels resting orders when trading goes off.
- **Portfolio (WP1.7)** updates today's `pnl_daily` row at least once a minute, including on days without trades. It creates the first row, which is what lets the engine approve anything. Position rows carry a cost basis above zero, and `as_of` is the time of the newest fill included.

What it costs:

- The ingester publishes a book only when it changes, so a quiet market looks stale after 5 seconds and its intents are rejected. Republishing unchanged books would fix that without loosening the limit.
- Decisions are made one at a time per mode. That is ample at 30 orders a minute.
