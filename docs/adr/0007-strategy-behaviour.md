# 0007. Strategy behaviour

- Status: Accepted
- Date: 2026-12-22

## Context

The README says a strategy trades when `model probability - price - fee > margin` and prefers resting orders. It doesn't say how far to trust the model against the market, when to buy at once, when to sell, or how a strategy avoids asking twice.

Public tests of forecast-driven trading on Kalshi's daily-high markets lost money after fees, and found the market's prices more accurate than free forecasts ([24 cities](https://github.com/ethanliii/kalshi-weather-edge), [7 cities](https://github.com/k1hbles/kalshi-edge), [7,590 city-days](https://arxiv.org/html/2609.23969v1)). A large disagreement is more often a model error than a bargain. Resting orders lost less than taking.

## Decision

**What a contract is worth.** `model_weight` × the model's probability + the rest × the middle of the best bid and ask. The default is one half, until settled predictions can set it. If the spread is over 10 cents the middle means little, so the market is skipped.

**When it trades.** Edges are per contract, after fees, at the size asked for.

- *Make:* rest a whole-cent, post-only bid, one cent above the best bid or level with it, if that leaves `RISK_MIN_EDGE`. Never under the best bid, where it would only fill after the price had moved against it.
- *Take:* buy at the ask if that leaves `STRATEGY_TAKE_EDGE`. Off by default (`STRATEGY_ALLOW_TAKE`).
- *Exit:* sell what is held at the bid if it pays `STRATEGY_EXIT_EDGE` more than the contracts are worth.
- It never buys the side opposite to what it holds. The risk engine counts that as more exposure.

**Fees** follow Kalshi's fee types and round an order's cash total to a cent. An unknown or flat fee type means no trade. The risk engine keeps its own estimate as an independent check.

**Interfaces.** `Strategy` in `common.protocols` is unchanged. Fees come in through the constructor, and the time is the book's `received_ts`.

**One request per market at a time.** A market is blocked while an order works, an intent has no verdict (1 minute), an approval has no order (10 minutes, as long as the risk engine reserves room for it), or a fill isn't in `positions` yet. After a refusal, the same prediction may ask for the same action again after 5 minutes. The rule is checked again inside the transaction that saves the decision.

**Which predictions count.** Only those from a `live` row in `model_versions`. Shadow models are ignored.

**Skips** are saved once per prediction and reason, not on every change of the book.

## Consequences

What other services must do:

- **Weather model (WP1.3)** registers its version in `model_versions` and saves each prediction before publishing it, so none is lost while the strategy is down.
- **Execution (WP1.6)** cancels a resting buy when its prediction expires or a newer one replaces it. The strategy can't cancel, and it won't act in that market until the order is gone.
- **Portfolio (WP1.7)** keeps `positions.as_of` at the newest fill included. Until a fill is in a position, its market stays blocked.

What it costs:

- Blending halves the edge the strategy sees, so it trades less.
- The risk engine sizes with the model's own probability, not the blend. Its Kelly target is therefore larger than the blend alone would give. The dollar caps still apply.
- With resting orders only, some good trades never fill.
