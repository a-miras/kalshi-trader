"""Single-user authentication: one password, signed session tokens.

Logging in with the password returns a session token, set as an ``HttpOnly``
cookie for the dashboard. Scripts can send the same token as
``Authorization: Bearer <token>``. A token is ``<expiry>.<nonce>.<signature>``,
where the signature is HMAC-SHA256 over ``<expiry>.<nonce>`` with
``API_SESSION_SECRET``. Nothing is stored server side, so changing the secret
logs every session out.

Failed logins are throttled: after :data:`MAX_FAILURES` wrong passwords within
:data:`FAILURE_WINDOW`, further attempts are refused until the window passes.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from collections import deque
from datetime import UTC, datetime, timedelta

__all__ = [
    "COOKIE_NAME",
    "FAILURE_WINDOW",
    "MAX_FAILURES",
    "LoginThrottle",
    "SessionSigner",
    "check_password",
]

COOKIE_NAME = "kalshi_session"
MAX_FAILURES = 10
FAILURE_WINDOW = timedelta(minutes=5)


def check_password(given: str, expected: str) -> bool:
    """Compare passwords in constant time."""
    return hmac.compare_digest(given.encode(), expected.encode())


class SessionSigner:
    """Issues and checks session tokens."""

    def __init__(self, secret: str, lifetime: timedelta) -> None:
        self._key = secret.encode()
        self.lifetime = lifetime

    def _sign(self, body: str) -> str:
        digest = hmac.new(self._key, body.encode(), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()

    def issue(self, now: datetime) -> tuple[str, datetime]:
        """A new token and the time it expires."""
        expires = now + self.lifetime
        body = f"{int(expires.timestamp())}.{secrets.token_urlsafe(16)}"
        return f"{body}.{self._sign(body)}", expires

    def expires_at(self, token: str) -> datetime | None:
        """When a token expires, or None if it is malformed. Does not check the signature."""
        try:
            return datetime.fromtimestamp(int(token.split(".", 1)[0]), UTC)
        except (ValueError, OverflowError, OSError):
            return None

    def verify(self, token: str | None, now: datetime) -> bool:
        """True if the token was signed with our key and has not expired."""
        if not token:
            return False
        body, _, signature = token.rpartition(".")
        expiry, sep, nonce = body.partition(".")
        if not sep or not nonce or not signature:
            return False
        if not hmac.compare_digest(signature, self._sign(body)):
            return False
        try:
            expires = datetime.fromtimestamp(int(expiry), UTC)
        except (ValueError, OverflowError, OSError):
            return False
        return now < expires


class LoginThrottle:
    """Counts recent failed logins and refuses attempts once there are too many."""

    def __init__(
        self, max_failures: int = MAX_FAILURES, window: timedelta = FAILURE_WINDOW
    ) -> None:
        self._max = max_failures
        self._window = window
        self._failures: deque[datetime] = deque()

    def _prune(self, now: datetime) -> None:
        while self._failures and now - self._failures[0] >= self._window:
            self._failures.popleft()

    def blocked(self, now: datetime) -> bool:
        self._prune(now)
        return len(self._failures) >= self._max

    def record_failure(self, now: datetime) -> None:
        self._prune(now)
        self._failures.append(now)

    def reset(self) -> None:
        self._failures.clear()
