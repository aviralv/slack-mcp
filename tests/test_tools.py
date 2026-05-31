"""Tests for tool behavior: dm_status, unreads, mark_read, reactions."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp.exceptions import ToolError

from slack_mcp.config import SlackConfig
from slack_mcp.tools import register_tools


def _members(*ids: str) -> dict:
    """Build a users.conversations response declaring membership in `ids`.

    DM IDs (D...) get is_im=True so unread_count flows to the DM bucket;
    others are treated as channels. Empty unread_count by default.
    """
    return {"channels": [
        {"id": i, "is_im": i.startswith("D"), "unread_count": 0}
        for i in ids
    ]}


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


class TestSlackMentionStatus:
    """Test the mention_status tool."""

    def _parse_result(self, raw: str) -> list:
        return json.loads(
            raw.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n")[1]
            .split("\n[END UNTRUSTED CONTENT")[0]
        )

    async def test_invalid_json_raises(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_mention_status"]

        with pytest.raises(ToolError, match="valid JSON"):
            await fn(mock_ctx, mentions="not json", user_id="USELF")

    async def test_empty_array_raises(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_mention_status"]

        with pytest.raises(ToolError, match="No mentions"):
            await fn(mock_ctx, mentions="[]", user_id="USELF")

    async def test_invalid_user_id_raises(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_mention_status"]

        with pytest.raises(ToolError, match="user_id"):
            await fn(mock_ctx, mentions='[{"channel":"C1","ts":"1.0"}]', user_id="bad")

    async def test_invalid_active_since_ts_raises(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_mention_status"]

        with pytest.raises(ToolError, match="active_since_ts"):
            await fn(mock_ctx,
                     mentions='[{"channel":"C1","ts":"1.0"}]',
                     user_id="USELF",
                     active_since_ts="yesterday")

    async def test_resolved_via_reply_users(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_mention_status"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "conversations.replies":
                return {"messages": [
                    {"ts": "100.0", "user": "UOTHER", "text": "Hey <@USELF>",
                     "reply_users": ["USELF"], "reactions": []},
                    {"ts": "100.1", "user": "USELF", "text": "Got it"},
                ]}
            return {"messages": []}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx,
                              mentions='[{"channel":"C001","ts":"100.0"}]',
                              user_id="USELF")

        data = self._parse_result(result)
        assert data[0]["status"] == "resolved"
        assert data[0]["signal"] == "reply_users"

    async def test_resolved_via_reaction(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_mention_status"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "conversations.replies":
                return {"messages": [
                    {"ts": "200.0", "user": "UOTHER", "text": "Hey <@USELF>",
                     "reply_users": [], "reactions": [
                         {"name": "white_check_mark", "users": ["USELF"]}
                     ]},
                ]}
            return {"messages": []}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx,
                              mentions='[{"channel":"C001","ts":"200.0"}]',
                              user_id="USELF")

        data = self._parse_result(result)
        assert data[0]["status"] == "resolved"
        assert data[0]["signal"] == "reaction"

    async def test_resolved_via_same_channel_reply(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_mention_status"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "conversations.replies":
                return {"messages": [
                    {"ts": "300.0", "user": "UOTHER", "text": "Hey <@USELF>",
                     "reply_users": [], "reactions": []},
                ]}
            if method == "conversations.history":
                return {"messages": [
                    {"ts": "300.5", "user": "USELF", "text": "Done"},
                ]}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx,
                              mentions='[{"channel":"C001","ts":"300.0"}]',
                              user_id="USELF")

        data = self._parse_result(result)
        assert data[0]["status"] == "resolved"
        assert data[0]["signal"] == "same_channel_reply"

    async def test_dm_short_circuit_resolved(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_mention_status"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            return {"messages": [
                {"user": "USELF", "text": "My reply", "ts": "400.1"},
                {"user": "UOTHER", "text": "Hey", "ts": "400.0"},
            ]}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx,
                              mentions='[{"channel":"D001","ts":"400.0"}]',
                              user_id="USELF")

        data = self._parse_result(result)
        assert data[0]["status"] == "resolved"
        assert data[0]["signal"] == "dm_last_sender"

    async def test_dm_short_circuit_unresolved(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_mention_status"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            return {"messages": [
                {"user": "UOTHER", "text": "You there?", "ts": "500.0"},
            ]}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx,
                              mentions='[{"channel":"D002","ts":"500.0"}]',
                              user_id="USELF")

        data = self._parse_result(result)
        assert data[0]["status"] == "unresolved"
        assert data[0]["signal"] is None

    async def test_possibly_resolved_cross_channel(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_mention_status"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "conversations.replies":
                return {"messages": [
                    {"ts": "600.0", "user": "UOTHER", "text": "Hey <@USELF>",
                     "reply_users": [], "reactions": []},
                ]}
            return {"messages": []}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx,
                              mentions='[{"channel":"C001","ts":"600.0"}]',
                              user_id="USELF",
                              active_since_ts="700.0")

        data = self._parse_result(result)
        assert data[0]["status"] == "possibly_resolved"
        assert data[0]["signal"] == "cross_channel_activity"

    async def test_unresolved(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_mention_status"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "conversations.replies":
                return {"messages": [
                    {"ts": "700.0", "user": "UOTHER", "text": "Hey <@USELF>",
                     "reply_users": [], "reactions": []},
                ]}
            return {"messages": []}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx,
                              mentions='[{"channel":"C001","ts":"700.0"}]',
                              user_id="USELF")

        data = self._parse_result(result)
        assert data[0]["status"] == "unresolved"
        assert data[0]["signal"] is None

    async def test_multiple_mentions_parallel(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_mention_status"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            ch = kwargs.get("channel", "")
            if method == "conversations.replies" and ch == "C001":
                return {"messages": [
                    {"ts": "800.0", "user": "UOTHER", "text": "Hey",
                     "reply_users": ["USELF"], "reactions": []},
                ]}
            if method == "conversations.replies" and ch == "C002":
                return {"messages": [
                    {"ts": "801.0", "user": "UOTHER", "text": "Hey",
                     "reply_users": [], "reactions": []},
                ]}
            return {"messages": []}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx,
                              mentions='[{"channel":"C001","ts":"800.0"},{"channel":"C002","ts":"801.0"}]',
                              user_id="USELF")

        data = self._parse_result(result)
        assert len(data) == 2
        assert data[0]["status"] == "resolved"
        assert data[1]["status"] == "unresolved"

    async def test_api_error_graceful(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_mention_status"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        from slack_mcp.slack_client import SlackAPIError

        async def fake_api_call(method, **kwargs):
            raise SlackAPIError("channel_not_found", method)

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx,
                              mentions='[{"channel":"C999","ts":"900.0"}]',
                              user_id="USELF")

        data = self._parse_result(result)
        assert data[0]["status"] == "unresolved"
        assert "error" in data[0]


class TestSlackCatchUp:
    """Test the catch_up tool."""

    def _parse_result(self, raw: str) -> dict:
        return json.loads(
            raw.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n")[1]
            .split("\n[END UNTRUSTED CONTENT")[0]
        )

    async def test_missing_since_raises(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_catch_up"]

        with pytest.raises(ToolError, match="since"):
            await fn(mock_ctx, since="")

    async def test_empty_workspace_returns_empty_sections(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_catch_up"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "USELF"}
            if method == "stars.list":
                return {"items": []}
            if method == "users.conversations":
                return {"channels": []}
            if method == "search.messages":
                return {"messages": {"matches": [], "total": 0}}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx, since="1d", format="json")

        data = self._parse_result(result)
        assert data["my_user_id"] == "USELF"
        assert data["unanswered_dms"] == []
        assert data["unresolved_mentions"] == []
        assert data["channel_activity"] == {}
        assert data["summary"]["channels_scanned"] == 0

    async def test_unanswered_dm_surfaced(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_catch_up"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "USELF"}
            if method == "stars.list":
                return {"items": [
                    {"type": "im", "channel": {"id": "D001", "user": "UOTHER"}},
                ]}
            if method == "users.conversations":
                return {"channels": []}
            if method == "search.messages":
                return {"messages": {"matches": []}}
            if method == "conversations.history" and kwargs.get("channel") == "D001":
                return {"messages": [
                    {"user": "UOTHER", "text": "You there?", "ts": "111.111"},
                ]}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Other Person"}}}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx, since="1d", format="json")

        data = self._parse_result(result)
        assert len(data["unanswered_dms"]) == 1
        dm = data["unanswered_dms"][0]
        assert dm["channel_id"] == "D001"
        assert dm["person"] == "Other Person"
        assert dm["ts"] == "111.111"

    async def test_replied_dm_not_surfaced(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_catch_up"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "USELF"}
            if method == "stars.list":
                return {"items": [
                    {"type": "im", "channel": {"id": "D002", "user": "UOTHER"}},
                ]}
            if method == "users.conversations":
                return {"channels": []}
            if method == "search.messages":
                return {"messages": {"matches": []}}
            if method == "conversations.history":
                return {"messages": [
                    {"user": "USELF", "text": "Got it", "ts": "222.222"},
                ]}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx, since="1d", format="json")

        data = self._parse_result(result)
        assert data["unanswered_dms"] == []

    async def test_unresolved_mention_surfaced(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_catch_up"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "USELF"}
            if method == "stars.list":
                return {"items": []}
            if method == "users.conversations":
                return _members("C001")
            if method == "search.messages":
                q = kwargs.get("query", "")
                if q.startswith("to:me"):
                    return {"messages": {"matches": [
                        {"channel": {"id": "C001", "name": "engineering"},
                         "user": "UOTHER", "username": "Other",
                         "text": "Hey <@USELF> please review", "ts": "9999999999.000",
                         "permalink": "https://x/p9999999999000000"},
                    ]}}
                return {"messages": {"matches": []}}
            if method == "conversations.replies":
                return {"messages": [
                    {"ts": "9999999999.000", "user": "UOTHER",
                     "text": "Hey <@USELF> please review",
                     "reply_users": [], "reactions": []},
                ]}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Other"}}}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx, since="1d", format="json")

        data = self._parse_result(result)
        assert len(data["unresolved_mentions"]) == 1
        m = data["unresolved_mentions"][0]
        assert m["channel_id"] == "C001"
        assert m["channel_name"] == "#engineering"
        assert m["trigger"] == "direct"

    async def test_resolved_mention_dropped(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_catch_up"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "USELF"}
            if method == "stars.list":
                return {"items": []}
            if method == "users.conversations":
                return _members("C001")
            if method == "search.messages":
                q = kwargs.get("query", "")
                if q.startswith("to:me"):
                    return {"messages": {"matches": [
                        {"channel": {"id": "C001", "name": "eng"},
                         "user": "UOTHER", "text": "Hey <@USELF>", "ts": "9999999999.000"},
                    ]}}
                return {"messages": {"matches": []}}
            if method == "conversations.replies":
                return {"messages": [
                    {"ts": "9999999999.000", "user": "UOTHER",
                     "text": "Hey <@USELF>", "reply_users": [], "reactions": []},
                    {"ts": "9999999999.500", "user": "USELF", "text": "got it"},
                ]}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx, since="1d", format="json")

        data = self._parse_result(result)
        assert data["unresolved_mentions"] == []

    async def test_edited_mention_dropped(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_catch_up"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "USELF"}
            if method == "stars.list":
                return {"items": []}
            if method == "users.conversations":
                return _members("C001")
            if method == "search.messages":
                q = kwargs.get("query", "")
                if q.startswith("to:me"):
                    return {"messages": {"matches": [
                        {"channel": {"id": "C001", "name": "eng"},
                         "user": "UOTHER", "text": "Hey <@USELF>", "ts": "9999999999.000"},
                    ]}}
                return {"messages": {"matches": []}}
            if method == "conversations.replies":
                return {"messages": [
                    {"ts": "9999999999.000", "user": "UOTHER",
                     "text": "Hey everyone (edited)", "reply_users": [], "reactions": []},
                ]}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx, since="1d", format="json")

        data = self._parse_result(result)
        assert data["unresolved_mentions"] == []

    async def test_at_channel_trigger_labelled(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_catch_up"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "USELF"}
            if method == "stars.list":
                return {"items": []}
            if method == "users.conversations":
                return _members("C001")
            if method == "search.messages":
                q = kwargs.get("query", "")
                if "@channel" in q:
                    return {"messages": {"matches": [
                        {"channel": {"id": "C001", "name": "eng"},
                         "user": "UOTHER", "text": "<!channel> heads up", "ts": "9999999999.000"},
                    ]}}
                return {"messages": {"matches": []}}
            if method == "conversations.replies":
                return {"messages": [
                    {"ts": "9999999999.000", "user": "UOTHER",
                     "text": "<!channel> heads up", "reply_users": [], "reactions": []},
                ]}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx, since="1d", format="json")

        data = self._parse_result(result)
        assert len(data["unresolved_mentions"]) == 1
        assert data["unresolved_mentions"][0]["trigger"] == "channel"

    async def test_direct_mention_in_thread_reply_surfaced(self, mock_ctx):
        """Regression: mention in a reply (ts != thread_ts) — root doesn't carry the trigger."""
        tools = _capture_tools()
        fn = tools["slack_catch_up"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "USELF"}
            if method == "stars.list":
                return {"items": []}
            if method == "users.conversations":
                return _members("C001")
            if method == "search.messages":
                q = kwargs.get("query", "")
                if q.startswith("to:me"):
                    # Reply where ts != thread_ts: search returns the reply.
                    return {"messages": {"matches": [
                        {"channel": {"id": "C001", "name": "eng"},
                         "user": "UOTHER", "username": "Other",
                         "text": "Hey <@USELF> can you look?",
                         "ts": "9999999999.500",
                         "thread_ts": "9999999999.000"},
                    ]}}
                return {"messages": {"matches": []}}
            if method == "conversations.replies":
                return {"messages": [
                    # Root has no <@USELF> — the trigger is in the reply.
                    {"ts": "9999999999.000", "user": "UOTHER",
                     "text": "Anyone?", "reply_users": [], "reactions": []},
                    {"ts": "9999999999.500", "user": "UOTHER",
                     "text": "Hey <@USELF> can you look?", "reply_users": [], "reactions": []},
                ]}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx, since="1d", format="json")

        data = self._parse_result(result)
        assert len(data["unresolved_mentions"]) == 1
        m = data["unresolved_mentions"][0]
        assert m["ts"] == "9999999999.500"
        assert m["thread_ts"] == "9999999999.000"
        assert m["trigger"] == "direct"

    async def test_mention_channel_pulls_in_activity_without_star_or_unread(self, mock_ctx):
        """Channel where you got @-mentioned should be scanned for activity even if not starred/unread."""
        tools = _capture_tools()
        fn = tools["slack_catch_up"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        history_calls: list[str] = []

        async def fake_api_call(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "USELF"}
            if method == "stars.list":
                return {"items": []}
            if method == "users.conversations":
                return _members("C777")
            if method == "search.messages":
                q = kwargs.get("query", "")
                if q.startswith("to:me"):
                    return {"messages": {"matches": [
                        {"channel": {"id": "C777", "name": "obscure-channel"},
                         "user": "UOTHER", "text": "Hey <@USELF>",
                         "ts": "9999999999.000"},
                    ]}}
                return {"messages": {"matches": []}}
            if method == "conversations.replies":
                return {"messages": [
                    {"ts": "9999999999.000", "user": "UOTHER",
                     "text": "Hey <@USELF>", "reply_users": [], "reactions": []},
                ]}
            if method == "conversations.history":
                history_calls.append(kwargs.get("channel", ""))
                return {"messages": [
                    {"user": "UOTHER", "text": "context msg", "ts": "9999999999.500"},
                ], "has_more": False}
            if method == "conversations.info":
                return {"channel": {"name": "obscure-channel"}}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx, since="1d", format="json")

        data = self._parse_result(result)
        # Channel was neither starred nor unread, but a mention pulled it in.
        assert "C777" in history_calls
        assert "C777" in data["channel_activity"]
        assert data["summary"]["channels_scanned"] == 1

    async def test_mention_in_non_member_channel_dropped(self, mock_ctx):
        """Public channel hits from search.messages should NOT surface if you're not a member."""
        tools = _capture_tools()
        fn = tools["slack_catch_up"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "USELF"}
            if method == "stars.list":
                return {"items": []}
            if method == "users.conversations":
                # Member of C001 only; C999 is a public channel we can read but never joined.
                return _members("C001")
            if method == "search.messages":
                q = kwargs.get("query", "")
                if q.startswith("to:me"):
                    return {"messages": {"matches": [
                        {"channel": {"id": "C001", "name": "joined"},
                         "user": "UOTHER", "text": "Hey <@USELF>",
                         "ts": "9999999999.000"},
                        {"channel": {"id": "C999", "name": "not-joined"},
                         "user": "UOTHER", "text": "Hey <@USELF> in a channel you don't follow",
                         "ts": "9999999999.500"},
                    ]}}
                return {"messages": {"matches": []}}
            if method == "conversations.replies":
                return {"messages": [
                    {"ts": "9999999999.000", "user": "UOTHER",
                     "text": "Hey <@USELF>", "reply_users": [], "reactions": []},
                ]}
            if method == "conversations.history":
                return {"messages": [], "has_more": False}
            if method == "conversations.info":
                return {"channel": {"name": "joined"}}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx, since="1d", format="json")

        data = self._parse_result(result)
        channel_ids = {m["channel_id"] for m in data["unresolved_mentions"]}
        assert channel_ids == {"C001"}, f"expected only C001, got {channel_ids}"
        assert "C999" not in data["channel_activity"]

    async def test_starred_non_member_channel_dropped(self, mock_ctx):
        """Starred channel you've been removed from should not be scanned."""
        tools = _capture_tools()
        fn = tools["slack_catch_up"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        history_calls: list[str] = []

        async def fake_api_call(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "USELF"}
            if method == "stars.list":
                # User starred C100 once but is no longer a member.
                return {"items": [
                    {"type": "channel", "channel": {"id": "C100", "name": "old-fave"}},
                ]}
            if method == "users.conversations":
                return _members()  # not a member of anything
            if method == "search.messages":
                return {"messages": {"matches": []}}
            if method == "conversations.history":
                history_calls.append(kwargs.get("channel", ""))
                return {"messages": [], "has_more": False}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx, since="1d", format="json")

        data = self._parse_result(result)
        assert "C100" not in history_calls
        assert data["channel_activity"] == {}
        assert data["summary"]["channels_scanned"] == 0

    async def test_channel_activity_fetched(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_catch_up"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "USELF"}
            if method == "stars.list":
                return {"items": [
                    {"type": "channel", "channel": {"id": "C100", "name": "general"}},
                ]}
            if method == "users.conversations":
                return _members("C100")
            if method == "search.messages":
                return {"messages": {"matches": []}}
            if method == "conversations.history" and kwargs.get("channel") == "C100":
                return {"messages": [
                    {"user": "UOTHER", "text": "Hello channel", "ts": "9999999999.000"},
                ], "has_more": False}
            if method == "conversations.info":
                return {"channel": {"name": "general"}}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Other"}}}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx, since="1d", format="json")

        data = self._parse_result(result)
        assert "C100" in data["channel_activity"]
        assert data["channel_activity"]["C100"]["truncated"] is False
        assert len(data["channel_activity"]["C100"]["messages"]) == 1

    async def test_truncated_flag_set_on_has_more(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_catch_up"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "USELF"}
            if method == "stars.list":
                return {"items": [
                    {"type": "channel", "channel": {"id": "C100", "name": "general"}},
                ]}
            if method == "users.conversations":
                return _members("C100")
            if method == "search.messages":
                return {"messages": {"matches": []}}
            if method == "conversations.history":
                return {"messages": [
                    {"user": "UOTHER", "text": "msg", "ts": "9999999999.000"},
                ], "has_more": True}
            if method == "conversations.info":
                return {"channel": {"name": "general"}}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx, since="1d", format="json")

        data = self._parse_result(result)
        assert data["channel_activity"]["C100"]["truncated"] is True
        assert "C100" in data["summary"]["truncated_channels"]

    async def test_markdown_format_default(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_catch_up"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "USELF"}
            if method in ("stars.list", "users.conversations", "search.messages"):
                return {"items": [], "channels": [], "messages": {"matches": []}}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx, since="1d")

        assert "[BEGIN UNTRUSTED CONTENT FROM Slack]" in result
        assert "## Catch-up since" in result
        assert "### Unanswered DMs" in result
        assert "### Unresolved Mentions" in result
        assert "### Channel Activity" in result
        assert "### Summary" in result

    async def test_aggregate_threads_returns_summary(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_catch_up"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        async def fake_api_call(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "USELF"}
            if method == "stars.list":
                return {"items": [
                    {"type": "channel", "channel": {"id": "C100", "name": "eng"}},
                ]}
            if method == "users.conversations":
                return _members("C100")
            if method == "search.messages":
                return {"messages": {"matches": []}}
            if method == "conversations.history":
                return {"messages": [
                    {"user": "UOTHER", "text": "thread parent", "ts": "100.0",
                     "reply_count": 5, "thread_ts": "100.0",
                     "latest_reply": "150.0",
                     "reply_users": ["U1", "U2", "U3"]},
                ], "has_more": False}
            if method == "conversations.info":
                return {"channel": {"name": "eng"}}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx, since="1d", aggregate_threads=True, format="json")

        data = self._parse_result(result)
        msg = data["channel_activity"]["C100"]["messages"][0]
        assert msg["thread_summary"]["reply_count"] == 5
        assert msg["thread_summary"]["last_reply_ts"] == "150.0"
        assert msg["thread_summary"]["participants"] == ["U1", "U2", "U3"]

    async def test_max_total_short_circuits_channel_fetch(self, mock_ctx):
        tools = _capture_tools()
        fn = tools["slack_catch_up"]
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc-test", "d-cookie-test")

        history_calls: list[str] = []

        async def fake_api_call(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "USELF"}
            if method == "stars.list":
                return {"items": [
                    {"type": "im", "channel": {"id": "D001", "user": "U1"}},
                    {"type": "im", "channel": {"id": "D002", "user": "U2"}},
                    {"type": "channel", "channel": {"id": "C500", "name": "general"}},
                ]}
            if method == "users.conversations":
                return _members("D001", "D002", "C500")
            if method == "search.messages":
                return {"messages": {"matches": []}}
            if method == "conversations.history":
                ch = kwargs.get("channel", "")
                history_calls.append(ch)
                if ch.startswith("D"):
                    return {"messages": [
                        {"user": "UOTHER", "text": "ping", "ts": "111.111"},
                    ]}
                return {"messages": [
                    {"user": "UOTHER", "text": "msg", "ts": "9999999999.000"},
                ]}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "X"}}}
            return {}

        with patch("slack_mcp.tools.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api_call)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await fn(mock_ctx, since="1d", max_total=2, format="json")

        data = self._parse_result(result)
        assert data["channel_activity"] == {}
        assert "C500" not in history_calls
        reasons = [e for e in data["summary"]["errors"]
                   if e.get("channel_id") == "C500" and e.get("reason") == "budget_exceeded"]
        assert reasons
