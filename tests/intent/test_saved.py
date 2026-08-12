"""Dispatcher tests for slack_saved."""

import json
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

from slack_mcp.intent.reads import _slack_saved_impl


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
