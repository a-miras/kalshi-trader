"""Kalshi API request signing.

Every authenticated request carries three headers:

* ``KALSHI-ACCESS-KEY``: the API key id
* ``KALSHI-ACCESS-TIMESTAMP``: Unix time in milliseconds (must be within 30 s of Kalshi's clock)
* ``KALSHI-ACCESS-SIGNATURE``: base64 signature of ``timestamp + METHOD + path``

``path`` starts at the API root (``/trade-api/v2/...``; the WebSocket path is
``/trade-api/ws/v2``) and excludes the host and query string.

Two key types are supported, detected from the private key itself:

* Ed25519: signs the message directly.
* RSA: RSA-PSS with SHA-256, MGF1-SHA256 and a salt as long as the digest (32 bytes).

The private key is loaded from a file and never logged or included in ``repr``.
"""

from __future__ import annotations

import base64
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa
from cryptography.hazmat.primitives.serialization import load_pem_private_key

__all__ = [
    "HEADER_KEY",
    "HEADER_SIGNATURE",
    "HEADER_TIMESTAMP",
    "PSS_PADDING",
    "WS_SIGN_PATH",
    "Signer",
    "message_to_sign",
]

HEADER_KEY: Final = "KALSHI-ACCESS-KEY"
HEADER_TIMESTAMP: Final = "KALSHI-ACCESS-TIMESTAMP"
HEADER_SIGNATURE: Final = "KALSHI-ACCESS-SIGNATURE"
WS_SIGN_PATH: Final = "/trade-api/ws/v2"

PSS_PADDING: Final = padding.PSS(
    mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH
)
"""Kalshi's RSA-PSS parameters: SHA-256, MGF1-SHA256, salt length = digest length."""

# gitleaks flags these lines because a class name sits next to the word "key"; no secret here.
type PrivateKey = ed25519.Ed25519PrivateKey | rsa.RSAPrivateKey  # gitleaks:allow
_KEY_CLASSES = (ed25519.Ed25519PrivateKey, rsa.RSAPrivateKey)  # gitleaks:allow


def message_to_sign(timestamp_ms: int, method: str, path: str) -> bytes:
    """The exact bytes Kalshi expects to be signed.

    ``path`` may be a full URL or include a query string; only the path is used.
    """
    bare_path = urlsplit(path).path
    if not bare_path.startswith("/trade-api/"):
        raise ValueError(f"path must start at the API root (/trade-api/...), got {bare_path!r}")
    return f"{timestamp_ms}{method.upper()}{bare_path}".encode()


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


class Signer:
    """Signs requests with a Kalshi API key (Ed25519 or RSA)."""

    __slots__ = ("_clock_ms", "_key", "key_id")

    def __init__(
        self,
        key_id: str,
        private_key: PrivateKey,
        clock_ms: Callable[[], int] = _now_ms,
    ) -> None:
        if not key_id:
            raise ValueError("key_id is required")
        if not isinstance(private_key, _KEY_CLASSES):
            raise TypeError(
                f"unsupported key type {type(private_key).__name__}; Kalshi accepts Ed25519 or RSA"
            )
        self.key_id = key_id
        self._key = private_key
        self._clock_ms = clock_ms

    @classmethod
    def from_pem(cls, key_id: str, pem: bytes, clock_ms: Callable[[], int] = _now_ms) -> Signer:
        """Load an unencrypted PEM private key (PKCS#8 or traditional)."""
        key = load_pem_private_key(pem, password=None)
        if not isinstance(key, _KEY_CLASSES):
            raise TypeError(
                f"unsupported key type {type(key).__name__}; Kalshi accepts Ed25519 or RSA"
            )
        return cls(key_id, key, clock_ms)

    @classmethod
    def from_file(cls, key_id: str, path: Path, clock_ms: Callable[[], int] = _now_ms) -> Signer:
        """Load the private key from a file such as ``secrets/kalshi-demo.pem``."""
        if not path.is_file():
            raise FileNotFoundError(
                f"Kalshi private key file not found: {path}. See docs/runbooks/kalshi-demo-key.md."
            )
        return cls.from_pem(key_id, path.read_bytes(), clock_ms)

    @property
    def key_type(self) -> str:
        """``"ed25519"`` or ``"rsa"``."""
        return "ed25519" if isinstance(self._key, ed25519.Ed25519PrivateKey) else "rsa"

    def sign(self, message: bytes) -> str:
        """Base64 signature of ``message``."""
        if isinstance(self._key, ed25519.Ed25519PrivateKey):
            signature = self._key.sign(message)
        else:
            signature = self._key.sign(message, PSS_PADDING, hashes.SHA256())
        return base64.b64encode(signature).decode("ascii")

    def headers(self, method: str, path: str, timestamp_ms: int | None = None) -> dict[str, str]:
        """The three auth headers for one request."""
        ts = self._clock_ms() if timestamp_ms is None else timestamp_ms
        return {
            HEADER_KEY: self.key_id,
            HEADER_TIMESTAMP: str(ts),
            HEADER_SIGNATURE: self.sign(message_to_sign(ts, method, path)),
        }

    def __repr__(self) -> str:
        return f"Signer(key_id={self.key_id!r}, key_type={self.key_type!r})"
