# Runbook: Kalshi demo API key and the place-and-cancel check

Demo and production keys are separate, and demo money isn't real. Use the demo exchange for everything until the "Going live" checklist in the README is met.

## Create a demo key

1. Sign in at https://demo.kalshi.co (create a demo account if needed).
2. Go to **Account → API keys → Create new API key**. Ed25519 (the default) and RSA both work; the client detects the key type from the file.
3. Kalshi shows the **key id** and lets you download the **private key** once. Save it as `secrets/kalshi-demo.pem` in the repo. `secrets/` is gitignored, and so are `*.pem` and `*.key`.
4. In `.env` (never committed):

   ```
   KALSHI_ENV=demo
   KALSHI_KEY_ID=<the key id>
   KALSHI_PRIVATE_KEY_PATH=./secrets/kalshi-demo.pem
   ```

Never paste the private key into chat, issues or code. If it leaks, delete the key in Kalshi and create a new one.

## Run the Phase 0 check

```bash
make demo-order
```

The script refuses to run unless `KALSHI_ENV=demo`, and its URL is hard-coded to demo. It:

1. checks the exchange status and shows your demo balance;
2. picks an open market (or use `uv run python -m kalshi_client.demo_place_cancel --ticker <TICKER>`);
3. places 1 contract, buy YES at $0.01, post-only, so it rests on the book and doesn't fill;
4. confirms it is resting, cancels it, and confirms it is canceled.

It prints a JSON summary, then `OK: placed and canceled an order on the Kalshi demo exchange.`

## Troubleshooting

- **`HTTP 401 … INCORRECT_API_KEY_SIGNATURE`:** the key file doesn't match the key id, or it's a production key. Demo keys only work on demo.
- **`header_timestamp_expired`:** your computer's clock is off by more than 30 seconds. On Windows, go to Settings → Time & language → Date & time → **Sync now**.
- **`no open demo market found`:** pass `--ticker` with a market from demo.kalshi.co.
- **The exchange isn't trading:** the demo exchange has maintenance windows. Try again later.
- **`did not reach resting`:** Kalshi's reads can lag a little. The script retries for about 15 seconds and always tries to cancel. Check the order in the demo web app if this repeats.

## Rotate a key

Create the new key, update `secrets/kalshi-demo.pem` and `KALSHI_KEY_ID`, run `make demo-order`, then delete the old key in Kalshi.
