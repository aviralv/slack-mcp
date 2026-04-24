"""Shared fixtures for slack-mcp tests."""

from unittest.mock import MagicMock

import pytest

from slack_mcp.cache import ChannelCache, UserCache
from slack_mcp.config import SlackConfig
from slack_mcp.resilience import CircuitBreaker


@pytest.fixture
def mock_ctx():
    """Build a MagicMock that satisfies _get_deps / _get_cb / _get_caches."""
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


@pytest.fixture
def mock_ctx_mark_read_enabled():
    """Context with SLACK_MCP_MARK_READ_TOOL=true."""
    ctx = MagicMock()
    config = SlackConfig(token_path="/tmp/fake.json", mark_read_tool=True)
    ctx.request_context.lifespan_context = {
        "auth": MagicMock(),
        "config": config,
        "cb": CircuitBreaker(name="test"),
        "channel_cache": ChannelCache(),
        "user_cache": UserCache(),
    }
    return ctx


@pytest.fixture
def mock_ctx_reactions_enabled():
    """Context with SLACK_MCP_REACTION_TOOLS=true."""
    ctx = MagicMock()
    config = SlackConfig(token_path="/tmp/fake.json", reaction_tools=True)
    ctx.request_context.lifespan_context = {
        "auth": MagicMock(),
        "config": config,
        "cb": CircuitBreaker(name="test"),
        "channel_cache": ChannelCache(),
        "user_cache": UserCache(),
    }
    return ctx
