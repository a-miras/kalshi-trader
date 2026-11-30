"""Smoke test: the workspace is installed and shared packages import."""

import common


def test_common_package_imports() -> None:
    """The workspace package `common` is importable and versioned."""
    assert common.__version__ == "0.1.0"
