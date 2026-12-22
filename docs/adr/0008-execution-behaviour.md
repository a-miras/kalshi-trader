# 0008. Execution behaviour

- Status: Accepted
- Date: 2026-12-22

## Context

The README asks for an order state machine, a paper fill simulator, cancel-all and order groups, with no duplicate orders. It doesn't say how strict the simulator is, what happens when Kalshi doesn't answer, or when an order is canceled. ADR 0006 and ADR 0007 left some of that to this service. No event schema or table changes.

## Decision

**One order per approval.** The client order id is derived from the `intent_id`, and the `orders` row is saved as `submitted` before anything is sent. An order is sent once. After a timeout, a 5xx or a 409 it is looked up by its client order id, never sent again: [Kalshi only guarantees](https://docs.kalshi.com/getting_started/order_errors) to refuse a repeated id while the first order is open. If it can't be found for 60 seconds it becomes `rejected` with the reason `unconfirmed`. For 10 more minutes a sweep keeps looking, and cancels it if it turns up.

**Order types.** A `post_only` intent rests until canceled. Any other intent is immediate-or-cancel, so an order meant to take never rests at an old price. Sells that take are also reduce-only.

**Checked again before sending.** The approval is at most 30 seconds old and matches the saved decision, trading is on, the market is open, and a buy's forecast is still the newest. Otherwise the order is saved as `rejected`, so that the strategy and the risk engine see the outcome.

**When a resting order is canceled.** Checked every second:

- trading is off (on Kalshi this cancels everything on the account, including orders placed by hand);
- the market closed;
- for buys, the forecast expired or a newer live one replaced it;
- the service stops.

**Paper fills** err on the strict side:

- *Taking* fills only against contracts in the book, level by level, and never the same contracts twice.
- *Resting* joins the back of the queue. Trades at our price first use up the queue; a trade at a worse price fills us. Contracts ahead of us that are canceled don't count, because they can't be told apart from trades still on their way.
- Fees are Kalshi's, with rounding carried over an order's fills.
- The queue position is in memory only, so a restart cancels paper orders.

**Order groups.** Each exchange shard gets one group (default 1000 contracts in 15 seconds). If Kalshi triggers it, execution trips the kill switch. The group is reset only when someone resumes trading.

**Finished means complete.** On Kalshi, an order becomes `executed` or `canceled` only once all its fills are saved. Orders are polled every second; the fill WebSocket is left for later.

**Fee model.** `strategy.fees` moved to `common.fees`, because the simulator needs the same formulas. The risk engine keeps its own.

**`MODE=live` is refused** until WP2.6.

## Consequences

What other services must do:

- **Portfolio (WP1.7)** reads the `fills` table, not only the `fill` events. A crash between saving and publishing can lose an event, but never a row. `fill_id` is unique. A canceled order can have fills.
- **Watchdog (WP1.10)** runs `python -m execution cancel-all` when the heartbeat is stale. It works without the service.

What it costs:

- Paper results will be somewhat worse than real ones for resting orders, on purpose.
- A new forecast cancels the order even if the probability is the same, and the next order starts at the back of the queue.
- Execution now also trips the kill switch, with `execution` as the actor. The risk engine never turns that back on by itself.
