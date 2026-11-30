"""Kalshi Trade API client.

Modules:
    signer: request signing (Ed25519 or RSA-PSS).
    rate_limit: token buckets and 429 backoff.
    models: typed request and response models, order direction mapping.
    rest: async REST client (httpx).
    orderbook: local order book maintained from snapshots and deltas.
    ws: WebSocket manager with sequence checks and resubscribe on reconnect.
    demo_place_cancel: the Phase 0 demo place-and-cancel script.
"""

__version__ = "0.1.0"
