"""Session tokens, the login throttle and API settings."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from api.auth import LoginThrottle, SessionSigner, check_password
from api.config import ApiSettings, load_api_settings

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
SECRET = "s" * 40


def test_issued_token_verifies_until_it_expires() -> None:
    signer = SessionSigner(SECRET, timedelta(hours=1))
    token, expires = signer.issue(NOW)
    assert expires == NOW + timedelta(hours=1)
    assert signer.verify(token, NOW)
    assert signer.verify(token, NOW + timedelta(minutes=59))
    assert not signer.verify(token, NOW + timedelta(hours=1))
    assert signer.expires_at(token) == expires


def test_tokens_are_unique() -> None:
    signer = SessionSigner(SECRET, timedelta(hours=1))
    assert signer.issue(NOW)[0] != signer.issue(NOW)[0]


@pytest.mark.parametrize("token", [None, "", "abc", "1.2", "..", "x.y.z"])
def test_malformed_tokens_are_refused(token: str | None) -> None:
    assert not SessionSigner(SECRET, timedelta(hours=1)).verify(token, NOW)


def test_tampered_or_foreign_tokens_are_refused() -> None:
    signer = SessionSigner(SECRET, timedelta(hours=1))
    token, _ = signer.issue(NOW)
    expiry, nonce, signature = token.split(".")
    longer = f"{int(expiry) + 86400}.{nonce}.{signature}"
    assert not signer.verify(longer, NOW)
    assert not signer.verify(f"{expiry}.{nonce}x.{signature}", NOW)
    other = SessionSigner("o" * 40, timedelta(hours=1))
    assert not other.verify(token, NOW)


def test_password_check() -> None:
    assert check_password("correct horse", "correct horse")
    assert not check_password("correct hors", "correct horse")
    assert not check_password("", "correct horse")


def test_throttle_blocks_after_too_many_failures_then_recovers() -> None:
    throttle = LoginThrottle(max_failures=3, window=timedelta(minutes=5))
    for i in range(3):
        assert not throttle.blocked(NOW)
        throttle.record_failure(NOW + timedelta(seconds=i))
    assert throttle.blocked(NOW + timedelta(seconds=10))
    assert not throttle.blocked(NOW + timedelta(minutes=5, seconds=3))


def test_throttle_reset_clears_failures() -> None:
    throttle = LoginThrottle(max_failures=1)
    throttle.record_failure(NOW)
    assert throttle.blocked(NOW)
    throttle.reset()
    assert not throttle.blocked(NOW)


def _settings(**env: str) -> ApiSettings:
    return ApiSettings(**env)  # type: ignore[arg-type]


def test_settings_need_a_password_and_a_long_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("API_PASSWORD", "API_SESSION_SECRET"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValidationError):
        load_api_settings(env_file=None)
    with pytest.raises(ValidationError, match="at least 8"):
        _settings(password="short", session_secret=SECRET)
    with pytest.raises(ValidationError, match="at least 32"):
        _settings(password="long enough", session_secret="too-short")


def test_settings_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_PASSWORD", "long enough")
    monkeypatch.setenv("API_SESSION_SECRET", SECRET)
    monkeypatch.setenv("API_ALLOWED_ORIGINS", "http://a:3000/, https://b.example")
    settings = load_api_settings(env_file=None)
    assert settings.password.get_secret_value() == "long enough"
    assert settings.allowed_origins == ("http://a:3000", "https://b.example")
    assert settings.port == 8000
    assert "long enough" not in repr(settings)
