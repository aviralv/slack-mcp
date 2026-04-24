"""TTL-based caches for channel names and user display names."""

from __future__ import annotations

import asyncio
import time


class _Cache:
    """Base TTL cache with async lock and lazy population."""

    def __init__(self, ttl: float = 1800.0) -> None:
        self._ttl = ttl
        self._data: dict[str, str] = {}
        self._populated_at: float = 0.0
        self._lock = asyncio.Lock()

    @property
    def is_stale(self) -> bool:
        return time.monotonic() - self._populated_at > self._ttl

    def get(self, key: str) -> str | None:
        return self._data.get(key)

    def populate(self, data: dict[str, str]) -> None:
        self._data = dict(data)
        self._populated_at = time.monotonic()

    def update(self, partial: dict[str, str]) -> None:
        self._data.update(partial)

    @property
    def lock(self) -> asyncio.Lock:
        return self._lock


class ChannelCache(_Cache):
    """Maps channel name → channel ID."""
    pass


class UserCache(_Cache):
    """Maps user ID → display name."""
    pass
