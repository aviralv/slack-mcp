"""Tests for new features: time parsing, cache, and tool gating."""

import time

import pytest

from slack_mcp.cache import ChannelCache, UserCache
from slack_mcp.tools import _parse_time_limit


class TestParseTimeLimit:
    def test_none_passthrough(self):
        assert _parse_time_limit(None) is None

    def test_empty_passthrough(self):
        assert _parse_time_limit("") == ""

    def test_unix_timestamp_passthrough(self):
        assert _parse_time_limit("1714000000") == "1714000000"

    def test_days(self):
        before = time.time()
        result = _parse_time_limit("1d")
        after = time.time()
        ts = float(result)
        assert before - 86400 - 1 <= ts <= after - 86400 + 1

    def test_hours(self):
        before = time.time()
        result = _parse_time_limit("3h")
        ts = float(result)
        assert before - 3 * 3600 - 1 <= ts <= time.time() - 3 * 3600 + 1

    def test_weeks(self):
        before = time.time()
        result = _parse_time_limit("2w")
        ts = float(result)
        assert before - 2 * 604800 - 1 <= ts <= time.time() - 2 * 604800 + 1

    def test_months(self):
        before = time.time()
        result = _parse_time_limit("1m")
        ts = float(result)
        assert before - 2592000 - 1 <= ts <= time.time() - 2592000 + 1

    def test_case_insensitive(self):
        result = _parse_time_limit("1D")
        assert result is not None
        assert float(result) > 0

    def test_whitespace_stripped(self):
        result = _parse_time_limit("  1d  ")
        assert result is not None
        assert float(result) > 0

    def test_invalid_unit_passthrough(self):
        assert _parse_time_limit("5x") == "5x"

    def test_no_number_passthrough(self):
        assert _parse_time_limit("abc") == "abc"


class TestChannelCache:
    def test_empty_cache(self):
        cache = ChannelCache()
        assert cache.get("general") is None
        assert cache.is_stale is True

    def test_populate_and_get(self):
        cache = ChannelCache()
        cache.populate({"general": "C123", "random": "C456"})
        assert cache.get("general") == "C123"
        assert cache.get("random") == "C456"
        assert cache.get("unknown") is None
        assert cache.is_stale is False

    def test_update_adds_entries(self):
        cache = ChannelCache()
        cache.populate({"general": "C123"})
        cache.update({"random": "C456"})
        assert cache.get("general") == "C123"
        assert cache.get("random") == "C456"

    def test_stale_after_ttl(self):
        cache = ChannelCache(ttl=0.01)
        cache.populate({"general": "C123"})
        assert cache.is_stale is False
        import time as _time
        _time.sleep(0.02)
        assert cache.is_stale is True


class TestUserCache:
    def test_empty_cache(self):
        cache = UserCache()
        assert cache.get("U123") is None

    def test_populate_and_get(self):
        cache = UserCache()
        cache.populate({"U123": "Alice", "U456": "Bob"})
        assert cache.get("U123") == "Alice"
        assert cache.get("U789") is None

    def test_incremental_update(self):
        cache = UserCache()
        cache.populate({"U123": "Alice"})
        cache.update({"U456": "Bob"})
        assert cache.get("U123") == "Alice"
        assert cache.get("U456") == "Bob"


class TestToolGating:
    def test_enabled_tools_filters_registration(self):
        from unittest.mock import MagicMock
        from slack_mcp.config import SlackConfig
        from slack_mcp.tools import register_tools

        mock_mcp = MagicMock()
        registered = []

        def fake_tool(**kwargs):
            def decorator(fn):
                registered.append(fn.__name__)
                return fn
            return decorator

        mock_mcp.tool = fake_tool

        config = SlackConfig(
            enabled_tools="slack_search,slack_users",
            token_path="/tmp/fake.json",
        )
        register_tools(mock_mcp, config=config)

        assert "slack_search" in registered
        assert "slack_users" in registered
        assert "slack_send_message" not in registered
        assert "slack_batch_history" not in registered

    def test_all_tools_registered_when_no_filter(self):
        from unittest.mock import MagicMock
        from slack_mcp.tools import register_tools

        mock_mcp = MagicMock()
        registered = []

        def fake_tool(**kwargs):
            def decorator(fn):
                registered.append(fn.__name__)
                return fn
            return decorator

        mock_mcp.tool = fake_tool

        register_tools(mock_mcp, config=None)

        assert len(registered) == 19
        assert "slack_search" in registered
        assert "slack_add_reaction" in registered
        assert "slack_catch_up" in registered
