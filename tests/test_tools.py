"""Tests for tool behavior: dm_status, unreads, mark_read, reactions."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp.exceptions import ToolError

from slack_mcp.config import SlackConfig
from slack_mcp.tools import register_tools


def _capture_tools(config: SlackConfig | None = None) -> dict:
    """Register tools against a mock MCP and return {name: fn} mapping."""
    mock_mcp = MagicMock()
    captured = {}

    def fake_tool(**kwargs):
        def decorator(fn):
            captured[fn.__name__] = fn
            return fn
        return decorator

    mock_mcp.tool = fake_tool
    register_tools(mock_mcp, config=config)
    return captured


class TestSlackMarkRead:
    """Test execution-time gating of slack_mark_read."""

    async def test_disabled_raises_tool_error(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_mark_read"]

        with pytest.raises(ToolError, match="disabled"):
            await fn(mock_ctx, channel="C123", ts="1234567890.000001")

    async def test_enabled_calls_conversations_mark(self, mock_ctx_mark_read_enabled):
        tools = _capture_tools()
        fn = tools["slack_mark_read"]

        with patch("slack_mcp.tools._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {"ok": True}
            result = await fn(mock_ctx_mark_read_enabled, channel="C123", ts="1234567890.000001")

        assert "Marked C123 as read" in result
        mock_call.assert_called_once()
        args = mock_call.call_args
        assert args[0][2] == "conversations.mark"
        assert args[1]["channel"] == "C123"
        assert args[1]["ts"] == "1234567890.000001"


class TestReactionTools:
    """Test execution-time gating and API calls for reaction tools."""

    async def test_add_reaction_disabled(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_add_reaction"]

        with pytest.raises(ToolError, match="disabled"):
            await fn(mock_ctx, channel="C123", timestamp="1234.5678", name="thumbsup")

    async def test_remove_reaction_disabled(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_remove_reaction"]

        with pytest.raises(ToolError, match="disabled"):
            await fn(mock_ctx, channel="C123", timestamp="1234.5678", name="thumbsup")

    async def test_add_reaction_enabled(self, mock_ctx_reactions_enabled):
        tools = _capture_tools()
        fn = tools["slack_add_reaction"]

        with patch("slack_mcp.tools._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {"ok": True}
            result = await fn(mock_ctx_reactions_enabled, channel="C123", timestamp="1234.5678", name="eyes")

        assert ":eyes:" in result
        mock_call.assert_called_once()
        args = mock_call.call_args
        assert args[0][2] == "reactions.add"
        assert args[1]["name"] == "eyes"

    async def test_remove_reaction_enabled(self, mock_ctx_reactions_enabled):
        tools = _capture_tools()
        fn = tools["slack_remove_reaction"]

        with patch("slack_mcp.tools._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {"ok": True}
            result = await fn(mock_ctx_reactions_enabled, channel="C123", timestamp="1234.5678", name="eyes")

        assert "Removed :eyes:" in result
        args = mock_call.call_args
        assert args[0][2] == "reactions.remove"


class TestSlackDmStatus:
    """Test the dm_status tool."""

    async def test_invalid_json_raises(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_dm_status"]

        with pytest.raises(ToolError, match="valid JSON"):
            await fn(mock_ctx, channels="not json")

    async def test_empty_array_raises(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_dm_status"]

        with pytest.raises(ToolError, match="No channels"):
            await fn(mock_ctx, channels="[]")

    async def test_replied_status(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_dm_status"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "USELF"}
            if method == "conversations.history":
                return {"messages": [
                    {"user": "USELF", "text": "My reply", "ts": "111.222"},
                    {"user": "UOTHER", "text": "Their msg", "ts": "111.111"},
                ]}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Me"}}}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx, channels='["D001"]')

        data = json.loads(result.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n")[1].split("\n[END UNTRUSTED CONTENT")[0])
        assert len(data) == 1
        assert data[0]["status"] == "replied"
        assert data[0]["channel_id"] == "D001"

    async def test_unanswered_status(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_dm_status"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "USELF"}
            if method == "conversations.history":
                return {"messages": [
                    {"user": "UOTHER", "text": "Hey, you there?", "ts": "222.333"},
                ]}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Other Person"}}}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx, channels='["D002"]')

        data = json.loads(result.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n")[1].split("\n[END UNTRUSTED CONTENT")[0])
        assert data[0]["status"] == "unanswered"
        assert data[0]["last_message_from"] == "Other Person"


class TestSlackUnreads:
    """Test the unreads tool."""

    async def test_no_unreads(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_unreads"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "users.conversations":
                return {"channels": [
                    {"id": "C001", "unread_count": 0, "name": "general"},
                ]}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx)

        data = json.loads(result.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n")[1].split("\n[END UNTRUSTED CONTENT")[0])
        assert data["channels"] == []
        assert data["total_unread"] == 0

    async def test_prioritizes_im_over_mpim(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_unreads"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "users.conversations":
                return {"channels": [
                    {"id": "G001", "is_mpim": True, "unread_count": 5, "name": "group-chat"},
                    {"id": "D001", "is_im": True, "unread_count": 2, "name": "dm-with-someone"},
                ]}
            if method == "conversations.history":
                return {"messages": [
                    {"user": "UOTHER", "text": "Latest msg", "ts": "999.000"},
                ]}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Somebody"}}}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx)

        data = json.loads(result.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n")[1].split("\n[END UNTRUSTED CONTENT")[0])
        channels = data["channels"]
        assert len(channels) == 2
        assert channels[0]["type"] == "im"
        assert channels[1]["type"] == "mpim"
        assert data["total_unread"] == 7
