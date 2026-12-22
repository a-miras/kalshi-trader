# 0011. Weather model v1

- Status: Accepted
- Date: 2026-12-22

## Context

WP1.3 needs a probability for every daily-high bracket. Three things in the README stood in the way:

- **No history to learn from.** The planned input was the NWS forecasts of WP1.2, and we only have those from the day the collector started. NOAA's NBM archive has station forecasts of the daily high, with their uncertainty, since 2020. The README had NBM in Phase 4.
- **`Market` doesn't say what a bracket means.** A model gets a market without its temperature limits.
- **The settlement source changed.** Since August 2026 Kalshi names The Weather Company, not the NWS climate report.

## Decision

**NBM is the input.** The small text bulletin ("NBP") moves from Phase 4 into WP1.3. The runs of 01, 07, 13 and 19 UTC are used, because every year has them. The large model feeds stay in Phase 4.

**`common.domain.Market` gets an optional `strike`** (`type`, `floor`, `cap`), with Kalshi's own meaning: `greater` and `less` leave the limit out, `between` includes both. Nothing else uses `Market` yet. No event schema or table changes.

**The model is one bell curve per city and day.**

- *Middle:* NBM's expected high plus the city's average error in that season.
- *Width:* from NBM's own uncertainty and the hours ahead, times a factor for the city.
- Brackets are read off the curve at the same rounded points, so a day's probabilities add up to exactly 1.
- It learns from the last 365 days. NBM ran a degree cold in 2022 and doesn't now, so older years make it worse.

**Truth** is The Weather Company's number where Kalshi published it (`expiration_value`), and NOAA's climate record (GHCN-Daily) before that. They agreed on all 350 city-days compared.

**When it stays silent:**

- after 7 AM local standard time on the day itself, when the real temperature matters more than a forecast (WP4.3);
- when the newest forecast run is over 9 hours old;
- when an event's brackets leave a gap or overlap.

**Each version is recorded** in `model_versions` with its parameters, as `live`, the first time it runs. The same version with other parameters is refused. A status changed later is left alone, so a version can be retired by hand.

**`MODE=live` is refused.** See the first consequence.

## Consequences

- **The model is less accurate than Kalshi's price**, and so is every mix of the two that was tested ([results](../models/weather-v1.md)). It exists to run the whole system on fake money and as something to beat. It should not trade real money until it, or its mix with the price, beats the price on at least 200 settled predictions.
- With the default `STRATEGY_MODEL_WEIGHT` of 0.5, expect paper losses.
- Parameters are a file in the repo. Refit it every few months, or when NBM gets a new version, and give it a new version number.
- `signals` now reads settled markets from Kalshi's real exchange in every mode. They are public and the client has no key, so it can't trade.
