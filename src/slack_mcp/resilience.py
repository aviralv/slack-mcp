"""Circuit breaker for Slack API calls."""

from __future__ import annotations

import asyncio
import logging
import time
from enum import Enum
from typing import Callable, Coroutine, TypeVar

import httpx

T = TypeVar("T")
_logger = logging.getLogger("slack_mcp")


class CircuitState(Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitOpenError(Exception):
    """Raised when the circuit breaker is OPEN and rejecting calls."""

    def __init__(self, name: str, retry_after: float) -> None:
        self.name = name
        self.retry_after = retry_after
        remaining = max(0.0, retry_after - time.monotonic())
        super().__init__(
            f"Circuit '{name}' is OPEN. Retry in {remaining:.0f}s."
        )


def _is_server_error(exc: BaseException) -> bool:
    """Return True only for HTTP 5xx errors (not Slack app-level errors)."""
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500


class CircuitBreaker:
    """Async three-state circuit breaker.

    States:
      CLOSED     -- normal; consecutive server errors increment counter
      OPEN       -- calls rejected; transitions to HALF_OPEN after timeout
      HALF_OPEN  -- one probe call allowed; success closes, failure reopens
    """

    def __init__(
        self,
        name: str = "slack",
        failure_threshold: int = 5,
        recovery_timeout: float = 60.0,
        half_open_max_calls: int = 1,
        should_trip: Callable[[BaseException], bool] = _is_server_error,
    ) -> None:
        self.name = name
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.half_open_max_calls = half_open_max_calls
        self.should_trip = should_trip

        self._state = CircuitState.CLOSED
        self._failure_count = 0
        self._opened_at: float = 0.0
        self._half_open_calls = 0
        self._lock = asyncio.Lock()

    @property
    def state(self) -> CircuitState:
        return self._state

    async def call(self, fn: Callable[[], Coroutine[None, None, T]]) -> T:
        """Execute a zero-arg coroutine function through the circuit breaker.

        The callable is invoked *after* the state check passes, so no coroutine
        is created (and therefore never leaked) when the circuit is OPEN.
        """
        async with self._lock:
            self._maybe_transition()

            if self._state == CircuitState.OPEN:
                raise CircuitOpenError(
                    self.name, self._opened_at + self.recovery_timeout,
                )

            if self._state == CircuitState.HALF_OPEN:
                if self._half_open_calls >= self.half_open_max_calls:
                    raise CircuitOpenError(
                        self.name, self._opened_at + self.recovery_timeout,
                    )
                self._half_open_calls += 1

        try:
            result = await fn()
        except BaseException as exc:
            async with self._lock:
                if self._state == CircuitState.HALF_OPEN:
                    self._half_open_calls = max(0, self._half_open_calls - 1)
                if self.should_trip(exc):
                    self._on_failure()
            raise

        async with self._lock:
            if self._state == CircuitState.HALF_OPEN:
                self._half_open_calls = max(0, self._half_open_calls - 1)
            self._on_success()

        return result

    def _maybe_transition(self) -> None:
        """OPEN -> HALF_OPEN after recovery timeout. Called under lock."""
        if self._state == CircuitState.OPEN:
            if time.monotonic() >= self._opened_at + self.recovery_timeout:
                self._state = CircuitState.HALF_OPEN
                self._half_open_calls = 0
                _logger.info(
                    "circuit_breaker name=%s transition=HALF_OPEN", self.name,
                )

    def _on_failure(self) -> None:
        """Record a trippable failure. Called under lock."""
        if self._state == CircuitState.HALF_OPEN:
            self._state = CircuitState.OPEN
            self._opened_at = time.monotonic()
            _logger.warning(
                "circuit_breaker name=%s transition=OPEN reason=probe_failed",
                self.name,
            )
            return

        self._failure_count += 1
        if self._failure_count >= self.failure_threshold:
            self._state = CircuitState.OPEN
            self._opened_at = time.monotonic()
            _logger.warning(
                "circuit_breaker name=%s transition=OPEN failures=%d",
                self.name, self.failure_threshold,
            )

    def _on_success(self) -> None:
        """Record a success. Called under lock."""
        if self._state == CircuitState.HALF_OPEN:
            self._state = CircuitState.CLOSED
            self._failure_count = 0
            _logger.info(
                "circuit_breaker name=%s transition=CLOSED", self.name,
            )
            return
        if self._failure_count > 0:
            self._failure_count = 0
