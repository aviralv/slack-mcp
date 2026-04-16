"""Observability: correlation IDs and tool call tracking."""

from __future__ import annotations

import logging
import sys
import time
import uuid
from contextvars import ContextVar
from typing import Awaitable, TypeVar

T = TypeVar("T")

_correlation_id: ContextVar[str] = ContextVar("correlation_id", default="-")
_logger = logging.getLogger("slack_mcp")


class CorrelationIdFilter(logging.Filter):
    """Inject the current correlation_id into every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.correlation_id = _correlation_id.get()  # type: ignore[attr-defined]
        return True


def setup_logging() -> None:
    """Configure the app logger with correlation ID support. Idempotent."""
    logger = logging.getLogger("slack_mcp")
    if logger.handlers:
        return

    logger.setLevel(logging.INFO)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s %(name)s [%(correlation_id)s] %(levelname)s %(message)s"
        )
    )
    handler.addFilter(CorrelationIdFilter())
    logger.addHandler(handler)
    logger.propagate = False
    logging.getLogger("httpx").setLevel(logging.WARNING)


async def track_tool_call(tool_name: str, coro: Awaitable[T]) -> T:
    """Run a coroutine with correlation ID and latency logging.

    Usage inside a tool closure::

        async def _run() -> str:
            auth, config = _get_deps(ctx)
            return await do_work()

        return await track_tool_call("slack_search", _run())

    Errors propagate unchanged.
    """
    cid = uuid.uuid4().hex[:8]
    token = _correlation_id.set(cid)
    start = time.monotonic()
    try:
        result = await coro
        duration_ms = (time.monotonic() - start) * 1000
        _logger.info(
            "tool_call tool=%s status=ok duration_ms=%.1f",
            tool_name, duration_ms,
        )
        return result
    except Exception:
        duration_ms = (time.monotonic() - start) * 1000
        _logger.info(
            "tool_call tool=%s status=error duration_ms=%.1f",
            tool_name, duration_ms,
        )
        raise
    finally:
        _correlation_id.reset(token)
