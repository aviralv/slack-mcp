"""Dispatcher tests for slack_saved."""

import json
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from slack_mcp.intent.reads import _slack_saved_impl, register_reads


def _parse(raw: str) -> dict:
    return json.loads(
        raw.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n")[1]
        .split("\n[END UNTRUSTED CONTENT")[0]
    )


class TestSlackSavedImpl:
    async def test_returns_items_with_due_dates(self, mock_ctx):
        async def fake_call(auth, config, method, **kwargs):
            if method == "saved.list":
                return {"saved_items": [{
                    "item_id": "C001", "ts": "1234567890.123", "item_type": "message",
                    "state": "in_progress", "date_due": 1780473600, "date_snoozed_until": 0,
                }]}
            if method == "conversations.history":
                return {"messages": [{"user": "U1", "text": "important note"}]}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Alice"}}}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock,
                   side_effect=fake_call):
            result = await _slack_saved_impl(mock_ctx, limit=10)

        data = _parse(result)
        assert data["type"] == "saved_items"
        assert len(data["items"]) == 1
        item = data["items"][0]
        assert item["user_name"] == "Alice"
        assert item["text"] == "important note"
        assert item["date_due"] == 1780473600
        assert datetime.fromisoformat(item["ts_iso"]).utcoffset() is not None

    async def test_empty(self, mock_ctx):
        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {"saved_items": []}
            result = await _slack_saved_impl(mock_ctx, limit=20)

        data = _parse(result)
        assert data["items"] == []

    @pytest.mark.parametrize(
        "requested,expected", [(0, 1), (1, 1), (20, 20), (50, 50), (51, 50), (99, 50), (100, 50)]
    )
    async def test_transport_uses_saved_specific_limit(self, mock_ctx, requested, expected):
        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {"saved_items": []}
            await _slack_saved_impl(mock_ctx, limit=requested)

        mock_call.assert_awaited_once_with(
            mock_ctx.request_context.lifespan_context["auth"],
            mock_ctx.request_context.lifespan_context["config"],
            "saved.list",
            limit=str(expected),
        )


class TestSlackSavedSchema:
    async def test_exposed_limit_bounds_and_default(self):
        mcp = FastMCP("test-saved")
        register_reads(mcp)
        async with Client(mcp) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
        limit_schema = tools["slack_saved"].inputSchema["properties"]["limit"]
        assert limit_schema["minimum"] == 1
        assert limit_schema["maximum"] == 50
        assert limit_schema["default"] == 20

    @pytest.mark.parametrize("limit", [0, 51, 100])
    async def test_invalid_limits_rejected_before_dispatch(self, limit):
        mcp = FastMCP("test-saved")
        register_reads(mcp)
        with patch("slack_mcp.intent.reads._slack_saved_impl", new_callable=AsyncMock) as impl:
            async with Client(mcp) as client:
                with pytest.raises(ToolError):
                    await client.call_tool("slack_saved", {"limit": limit})
            impl.assert_not_awaited()

    @pytest.mark.parametrize("limit", [1, 20, 50])
    async def test_valid_limits_dispatch(self, limit):
        mcp = FastMCP("test-saved")
        register_reads(mcp)
        with patch("slack_mcp.intent.reads._slack_saved_impl", new_callable=AsyncMock) as impl:
            impl.return_value = "ok"
            async with Client(mcp) as client:
                await client.call_tool("slack_saved", {"limit": limit})
            assert impl.await_count == 1
            assert impl.await_args.args[1] == limit
