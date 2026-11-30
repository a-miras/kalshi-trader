"""Exceptions raised by the Kalshi client."""

from __future__ import annotations

__all__ = [
    "KalshiApiError",
    "KalshiAuthError",
    "KalshiError",
    "KalshiNotFound",
    "KalshiRateLimitError",
    "KalshiTransportError",
    "OrderbookInconsistent",
]


class KalshiError(Exception):
    """Base class for every client error."""


class KalshiApiError(KalshiError):
    """Kalshi answered with an error status.

    ``code`` is Kalshi's machine-readable error code when the body has one,
    for example ``deprecated_v1_order_endpoint`` (HTTP 410) or ``invalid_parameters``.
    """

    def __init__(self, status: int, code: str | None, message: str, *, path: str) -> None:
        self.status = status
        self.code = code
        self.message = message
        self.path = path
        super().__init__(f"HTTP {status} on {path}: {code or 'error'}: {message}")


class KalshiAuthError(KalshiApiError):
    """401/403: bad key id, bad signature, expired timestamp or missing scope."""


class KalshiNotFound(KalshiApiError):
    """404. Kalshi's reads can briefly lag writes, so a fresh order may 404 once."""


class KalshiRateLimitError(KalshiApiError):
    """429 that persisted after all retries."""


class KalshiTransportError(KalshiError):
    """The request may not have reached Kalshi (timeout, connection error).

    For order creation the outcome is unknown: look the order up by its
    ``client_order_id`` instead of blindly retrying.
    """


class OrderbookInconsistent(KalshiError):
    """A delta would make a price level negative: the local book is out of sync."""
