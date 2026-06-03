"""Dispatcher tests for slack_search."""

import json
from unittest.mock import AsyncMock, patch

import pytest

from slack_mcp.intent.reads import _slack_search_impl


def _parse(raw: str) -> dict:
    return json.loads(
        raw.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n")[1]
        .split("\n[END UNTRUSTED CONTENT")[0]
    )


class TestSlackSearchImpl:
    async def test_messages_only(self, mock_ctx):
        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {"messages": {"matches": [
                {"channel": {"name": "general"}, "user": "U1", "text": "hi", "ts": "1.0",
                 "permalink": "https://x"},
            ], "total": 1}}
            result = await _slack_search_impl(
                mock_ctx, query="hello", count=5, sort="timestamp", search_type="messages",
            )

        data = _parse(result)
        assert data["type"] == "search_results"
        assert len(data["messages"]) == 1
        assert data["files"] == []

    async def test_files_only(self, mock_ctx):
        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {"files": {"matches": [
                {"name": "doc.pdf", "filetype": "pdf", "url_private": "https://x", "user": "U1"},
            ], "total": 1}}
            result = await _slack_search_impl(
                mock_ctx, query="report", count=20, sort="timestamp", search_type="files",
            )

        data = _parse(result)
        assert data["type"] == "search_results"
        assert data["messages"] == []
        assert len(data["files"]) == 1
