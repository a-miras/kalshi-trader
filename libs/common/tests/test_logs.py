"""Structured logging output."""

import io
import json
from collections.abc import Generator
from typing import Any
from uuid import uuid4

import pytest
import structlog

from common.logs import bind_correlation_id, configure_logging, correlation_context, get_logger


@pytest.fixture(autouse=True)
def reset_structlog() -> Generator[None]:
    yield
    structlog.reset_defaults()
    structlog.contextvars.clear_contextvars()


def _lines(buffer: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in buffer.getvalue().splitlines()]


def test_json_lines_with_service_level_and_utc_timestamp() -> None:
    out = io.StringIO()
    configure_logging("risk", stream=out)
    get_logger("test").info("intent rejected", market="KXTEST", reason="max_event_exposure")
    [line] = _lines(out)
    assert line["event"] == "intent rejected"
    assert line["service"] == "risk"
    assert line["level"] == "info"
    assert line["logger"] == "test"
    assert line["market"] == "KXTEST"
    assert line["ts"].endswith("Z")


def test_correlation_id_is_attached_to_later_lines() -> None:
    out = io.StringIO()
    configure_logging("strategy", stream=out)
    cid = uuid4()
    bind_correlation_id(cid)
    log = get_logger()
    log.info("one")
    log.info("two")
    assert [line["correlation_id"] for line in _lines(out)] == [str(cid), str(cid)]


def test_correlation_context_is_scoped() -> None:
    out = io.StringIO()
    configure_logging("execution", stream=out)
    cid = uuid4()
    log = get_logger()
    with correlation_context(cid):
        log.info("inside")
    log.info("outside")
    inside, outside = _lines(out)
    assert inside["correlation_id"] == str(cid)
    assert "correlation_id" not in outside


def test_level_filtering() -> None:
    out = io.StringIO()
    configure_logging("api", level="WARNING", stream=out)
    log = get_logger()
    log.info("hidden")
    log.warning("shown")
    assert [line["event"] for line in _lines(out)] == ["shown"]


def test_unknown_level_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown log level"):
        configure_logging("api", level="LOUD")


def test_logger_created_before_configure_follows_later_configuration() -> None:
    """Modules create loggers at import time, before the service configures logging."""
    early = get_logger("early")  # e.g. a module-level `log = get_logger(__name__)`
    out = io.StringIO()
    configure_logging("api", level="WARNING", stream=out)
    early.info("hidden")
    early.warning("shown", detail=1)
    [line] = _lines(out)  # JSON, filtered at WARNING
    assert line["event"] == "shown"
    assert line["logger"] == "early"
    assert line["service"] == "api"
