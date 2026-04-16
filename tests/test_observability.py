"""Tests for the observability module (correlation IDs, tool call tracking)."""

import asyncio
import logging

import pytest

from slack_mcp.observability import (
    CorrelationIdFilter,
    setup_logging,
    track_tool_call,
)


class TestCorrelationIdFilter:
    def test_injects_default_correlation_id(self):
        filt = CorrelationIdFilter()
        record = logging.LogRecord("test", logging.INFO, "", 0, "msg", (), None)
        filt.filter(record)
        assert record.correlation_id == "-"  # type: ignore[attr-defined]

    def test_always_returns_true(self):
        filt = CorrelationIdFilter()
        record = logging.LogRecord("test", logging.INFO, "", 0, "msg", (), None)
        assert filt.filter(record) is True


class TestSetupLogging:
    def test_idempotent(self):
        """Calling setup_logging twice doesn't add duplicate handlers."""
        logger = logging.getLogger("slack_mcp")
        setup_logging()
        count_after_first = len(logger.handlers)
        setup_logging()
        count_after_second = len(logger.handlers)
        assert count_after_second == count_after_first

    def test_httpx_suppressed(self):
        setup_logging()
        httpx_logger = logging.getLogger("httpx")
        assert httpx_logger.level >= logging.WARNING


class _RecordCapture(logging.Handler):
    """Test helper that collects log records in a list."""

    def __init__(self):
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)


class TestTrackToolCall:
    @pytest.fixture(autouse=True)
    def _capture_logs(self):
        """Attach a capturing handler to the slack_mcp logger for the test."""
        setup_logging()
        self.capture = _RecordCapture()
        logger = logging.getLogger("slack_mcp")
        logger.addHandler(self.capture)
        yield
        logger.removeHandler(self.capture)

    def test_returns_result(self):
        async def _inner():
            return "hello"

        result = asyncio.get_event_loop().run_until_complete(
            track_tool_call("test_tool", _inner())
        )
        assert result == "hello"

    def test_propagates_exception(self):
        async def _inner():
            raise ValueError("boom")

        with pytest.raises(ValueError, match="boom"):
            asyncio.get_event_loop().run_until_complete(
                track_tool_call("test_tool", _inner())
            )

    def test_logs_success(self):
        async def _inner():
            return "ok"

        asyncio.get_event_loop().run_until_complete(
            track_tool_call("my_tool", _inner())
        )

        msgs = [r.getMessage() for r in self.capture.records]
        assert any("tool=my_tool" in m and "status=ok" in m for m in msgs)

    def test_logs_error(self):
        async def _inner():
            raise RuntimeError("fail")

        with pytest.raises(RuntimeError):
            asyncio.get_event_loop().run_until_complete(
                track_tool_call("my_tool", _inner())
            )

        msgs = [r.getMessage() for r in self.capture.records]
        assert any("tool=my_tool" in m and "status=error" in m for m in msgs)

    def test_logs_duration_ms(self):
        async def _inner():
            return "x"

        asyncio.get_event_loop().run_until_complete(
            track_tool_call("dur_tool", _inner())
        )

        msgs = [r.getMessage() for r in self.capture.records]
        assert any("duration_ms=" in m for m in msgs)

    def test_correlation_id_set_on_record(self):
        """Each call stamps a unique correlation_id on the log record."""
        async def _inner():
            return "x"

        asyncio.get_event_loop().run_until_complete(
            track_tool_call("cid_tool", _inner())
        )

        for rec in self.capture.records:
            cid = getattr(rec, "correlation_id", None)
            if cid and cid != "-":
                assert len(cid) == 8
                assert all(c in "0123456789abcdef" for c in cid)
                return
        pytest.fail("No record had a non-default correlation_id")
