"""Tests for the circuit breaker (slack_mcp.resilience)."""

import asyncio

import httpx
import pytest

from slack_mcp.resilience import (
    CircuitBreaker,
    CircuitOpenError,
    CircuitState,
    _is_server_error,
)


def _make_http_error(status_code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://slack.com/api/test")
    response = httpx.Response(status_code, request=request)
    return httpx.HTTPStatusError("error", request=request, response=response)


async def _ok():
    return "ok"


async def _recovered():
    return "recovered"


class TestShouldTrip:
    def test_500_trips(self):
        assert _is_server_error(_make_http_error(500)) is True

    def test_503_trips(self):
        assert _is_server_error(_make_http_error(503)) is True

    def test_400_does_not_trip(self):
        assert _is_server_error(_make_http_error(400)) is False

    def test_429_does_not_trip(self):
        assert _is_server_error(_make_http_error(429)) is False

    def test_non_http_error_does_not_trip(self):
        assert _is_server_error(ValueError("boom")) is False


class TestCircuitBreakerClosed:
    async def test_success_stays_closed(self):
        cb = CircuitBreaker(failure_threshold=3)
        result = await cb.call(_ok)
        assert result == "ok"
        assert cb.state == CircuitState.CLOSED

    async def test_non_trippable_error_does_not_increment(self):
        cb = CircuitBreaker(failure_threshold=2)

        async def fail_400():
            raise _make_http_error(400)

        for _ in range(5):
            with pytest.raises(httpx.HTTPStatusError):
                await cb.call(fail_400)
        assert cb.state == CircuitState.CLOSED

    async def test_trippable_errors_open_circuit(self):
        cb = CircuitBreaker(failure_threshold=2)

        async def fail_500():
            raise _make_http_error(500)

        for _ in range(2):
            with pytest.raises(httpx.HTTPStatusError):
                await cb.call(fail_500)
        assert cb.state == CircuitState.OPEN

    async def test_success_resets_failure_count(self):
        cb = CircuitBreaker(failure_threshold=3)

        async def fail_500():
            raise _make_http_error(500)

        with pytest.raises(httpx.HTTPStatusError):
            await cb.call(fail_500)
        assert cb._failure_count == 1

        await cb.call(_ok)
        assert cb._failure_count == 0


class TestCircuitBreakerOpen:
    async def test_open_rejects_calls(self):
        cb = CircuitBreaker(failure_threshold=1, recovery_timeout=60.0)

        async def fail_500():
            raise _make_http_error(500)

        with pytest.raises(httpx.HTTPStatusError):
            await cb.call(fail_500)
        assert cb.state == CircuitState.OPEN

        with pytest.raises(CircuitOpenError) as exc_info:
            await cb.call(_ok)
        assert "OPEN" in str(exc_info.value)


class TestCircuitBreakerHalfOpen:
    async def test_transitions_to_half_open_after_timeout(self):
        cb = CircuitBreaker(failure_threshold=1, recovery_timeout=0.01)

        async def fail_500():
            raise _make_http_error(500)

        with pytest.raises(httpx.HTTPStatusError):
            await cb.call(fail_500)
        assert cb.state == CircuitState.OPEN

        await asyncio.sleep(0.02)

        result = await cb.call(_recovered)
        assert result == "recovered"
        assert cb.state == CircuitState.CLOSED

    async def test_probe_failure_reopens(self):
        cb = CircuitBreaker(failure_threshold=1, recovery_timeout=0.01)

        async def fail_500():
            raise _make_http_error(500)

        with pytest.raises(httpx.HTTPStatusError):
            await cb.call(fail_500)

        await asyncio.sleep(0.02)

        with pytest.raises(httpx.HTTPStatusError):
            await cb.call(fail_500)
        assert cb.state == CircuitState.OPEN
