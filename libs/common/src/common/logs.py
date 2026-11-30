"""Structured logging.

Each service calls :func:`configure_logging` once at startup. Every log line is
then a single JSON object with a UTC timestamp, level, service name and any
bound context, such as the correlation id that follows one decision from
prediction to fill across services.

Example::

    configure_logging("risk")
    log = get_logger(__name__)
    with correlation_context(envelope.correlation_id):
        log.info("intent rejected", market="KXHIGHNY-26DEC01-B45.5", reason="max_event_exposure")
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Generator
from contextlib import contextmanager
from typing import TextIO, cast
from uuid import UUID

import structlog
from structlog.typing import FilteringBoundLogger, Processor

__all__ = [
    "bind_correlation_id",
    "configure_logging",
    "correlation_context",
    "get_logger",
]


def configure_logging(
    service: str,
    level: str | int = "INFO",
    *,
    json: bool = True,
    stream: TextIO | None = None,
) -> None:
    """Configure structlog for this process.

    Args:
        service: Service name added to every line, e.g. ``"risk"``.
        level: Minimum level, as a name (``"DEBUG"``) or number.
        json: JSON lines (production) when true; colored console output when false.
        stream: Where to write. Defaults to stdout, which Docker collects.
    """
    if isinstance(level, str):
        levels = logging.getLevelNamesMapping()
        if level.upper() not in levels:
            raise ValueError(f"unknown log level: {level!r}")
        numeric_level = levels[level.upper()]
    else:
        numeric_level = level

    processors: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True, key="ts"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.processors.JSONRenderer() if json else structlog.dev.ConsoleRenderer(),
    ]
    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(numeric_level),
        logger_factory=structlog.PrintLoggerFactory(file=stream or sys.stdout),
        cache_logger_on_first_use=False,
    )
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(service=service)


def get_logger(name: str | None = None) -> FilteringBoundLogger:
    """Return a logger. ``name`` (usually ``__name__``) is added as ``logger``.

    Safe to call at import time: the logger stays lazy and picks up whatever
    :func:`configure_logging` sets later. (Calling ``.bind()`` here would fix
    the configuration at import time, before the service configured it.)
    """
    if name is None:
        return cast(FilteringBoundLogger, structlog.get_logger())
    return cast(FilteringBoundLogger, _NamedLogger(name))


class _NamedLogger:
    """Binds ``logger=<name>`` at call time, so the current configuration applies.

    (``logger`` is a reserved keyword of ``structlog.get_logger``, so it can't be
    passed as a lazy initial value.)
    """

    __slots__ = ("_name",)

    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, attr: str) -> object:
        return getattr(structlog.get_logger().bind(logger=self._name), attr)


def bind_correlation_id(correlation_id: UUID | str) -> None:
    """Tag all later log lines in this context (thread or asyncio task) with the id."""
    structlog.contextvars.bind_contextvars(correlation_id=str(correlation_id))


@contextmanager
def correlation_context(correlation_id: UUID | str) -> Generator[None]:
    """Bind the correlation id for the duration of a ``with`` block, then restore."""
    with structlog.contextvars.bound_contextvars(correlation_id=str(correlation_id)):
        yield
