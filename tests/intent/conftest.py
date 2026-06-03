"""Shared fixtures for intent dispatcher tests."""

from unittest.mock import MagicMock

import pytest

from slack_mcp.cache import ChannelCache, UserCache
from slack_mcp.config import SlackConfig
from slack_mcp.resilience import CircuitBreaker


@pytest.fixture
def mock_ctx():
    """MagicMock satisfying _get_deps / _get_cb / _get_caches for intent tools."""
    ctx = MagicMock()
    config = SlackConfig(token_path="/tmp/fake.json")
    ctx.request_context.lifespan_context = {
        "auth": MagicMock(),
        "config": config,
        "cb": CircuitBreaker(name="test"),
        "channel_cache": ChannelCache(),
        "user_cache": UserCache(),
    }
    return ctx
