"""Guards for the public-repo safety rules.

The repository is public, so these tests make sure the ignore rules that keep
secrets out of git stay in place, and that the example environment file is
safe to commit and defaults to the demo exchange in paper mode.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _read_env_example() -> dict[str, str]:
    """Parse .env.example into a dict of KEY -> value, ignoring comments."""
    values: dict[str, str] = {}
    for raw in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        assert sep, f"malformed line in .env.example: {raw!r}"
        values[key.strip()] = value.strip()
    return values


@pytest.mark.parametrize("pattern", [".env", "*.pem", "*.key", "secrets/"])
def test_gitignore_covers_secret_files(pattern: str) -> None:
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert pattern in (line.strip() for line in lines)


def test_env_example_defaults_to_safe_mode() -> None:
    env = _read_env_example()
    assert env["MODE"] == "paper"
    assert env["KALSHI_ENV"] == "demo"


def test_env_example_contains_no_real_secrets() -> None:
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "PRIVATE KEY-----" not in text
    assert re.search(r"sk-ant-[A-Za-z0-9_-]{10,}", text) is None
    assert _read_env_example()["ANTHROPIC_API_KEY"] == ""
