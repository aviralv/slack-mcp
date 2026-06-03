"""Dispatcher tests for slack_write."""

import json
from unittest.mock import AsyncMock, patch

import pytest

from slack_mcp.intent.schemas import WriteMarkRead, WriteSend, WriteUpdate
from slack_mcp.intent.writes import _slack_write_impl


def _parse(raw: str) -> dict:
    return json.loads(
        raw.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n")[1]
        .split("\n[END UNTRUSTED CONTENT")[0]
    )


class TestSlackWriteImpl:
    async def test_send_calls_chat_postmessage(self, mock_ctx):
        payload = WriteSend(action="send", channel="C001", text="hello")

        with patch("slack_mcp.intent.writes._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {"ok": True, "ts": "9999999999.000"}
            result = await _slack_write_impl(mock_ctx, payload)

        assert mock_call.call_args[0][2] == "chat.postMessage"
        assert mock_call.call_args[1]["channel"] == "C001"
        assert mock_call.call_args[1]["text"] == "hello"
        assert "thread_ts" not in mock_call.call_args[1]
        data = _parse(result)
        assert data["type"] == "message_sent"
        assert data["channel_id"] == "C001"
        assert data["ts"] == "9999999999.000"

    async def test_send_with_thread_ts_passes_through(self, mock_ctx):
        payload = WriteSend(
            action="send", channel="C001", text="reply",
            thread_ts="1234567890.123",
        )

        with patch("slack_mcp.intent.writes._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {"ok": True, "ts": "9999999999.001"}
            await _slack_write_impl(mock_ctx, payload)

        assert mock_call.call_args[1]["thread_ts"] == "1234567890.123"

    async def test_update_calls_chat_update(self, mock_ctx):
        payload = WriteUpdate(
            action="update", channel="C001",
            ts="1234567890.123", text="edited",
        )

        with patch("slack_mcp.intent.writes._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {"ok": True, "ts": "1234567890.123"}
            result = await _slack_write_impl(mock_ctx, payload)

        assert mock_call.call_args[0][2] == "chat.update"
        assert mock_call.call_args[1]["ts"] == "1234567890.123"
        data = _parse(result)
        assert data["type"] == "message_updated"

    async def test_mark_read_calls_conversations_mark(self, mock_ctx):
        payload = WriteMarkRead(
            action="mark_read", channel="C001", ts="1234567890.123",
        )

        with patch("slack_mcp.intent.writes._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {"ok": True}
            result = await _slack_write_impl(mock_ctx, payload)

        assert mock_call.call_args[0][2] == "conversations.mark"
        assert mock_call.call_args[1]["channel"] == "C001"
        assert mock_call.call_args[1]["ts"] == "1234567890.123"
        data = _parse(result)
        assert data["type"] == "marked_read"
