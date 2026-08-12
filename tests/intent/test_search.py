"""Dispatcher tests for slack_search."""

import json
from datetime import datetime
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
                {"channel": {"id": "C123", "name": "general"}, "user": "U1",
                 "text": "hi", "ts": "1.0", "permalink": "https://x"},
            ], "total": 1}}
            result = await _slack_search_impl(
                mock_ctx, query="hello", count=5, sort="timestamp", search_type="messages",
            )

        data = _parse(result)
        assert data["type"] == "search_results"
        assert len(data["messages"]) == 1
        msg = data["messages"][0]
        assert msg["channel_id"] == "C123"
        assert msg["channel_name"] == "general"
        assert msg["channel_type"] == "channel"
        assert datetime.fromisoformat(msg["ts_iso"]).utcoffset() is not None
        assert data["files"] == []

    async def test_messages_dm_resolves_user_id_to_display_name(self, mock_ctx):
        """Issue #20: 1:1 DM hits return ``channel.name`` as the other
        user's user_id. The dispatcher must resolve it to a display name
        and label ``channel_type='im'`` (issue #21).
        """
        def _mock_call(_auth, _config, method, **_kwargs):
            if method == "search.messages":
                return {"messages": {"matches": [
                    {"channel": {"id": "D082N3LR5D4", "name": "UQ2629UVD",
                                 "is_im": True},
                     "user": "aviral.vaid", "text": "Yes.", "ts": "1.0",
                     "permalink": "https://x"},
                ], "total": 1}}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Dimitri Georgi"}}}
            raise AssertionError(f"unexpected method: {method}")

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock,
                   side_effect=_mock_call), \
             patch("slack_mcp.intent._helpers._slack_call", new_callable=AsyncMock,
                   side_effect=_mock_call):
            result = await _slack_search_impl(
                mock_ctx, query="from:aviral.vaid", count=5, sort="timestamp",
                search_type="messages",
            )

        msg = _parse(result)["messages"][0]
        assert msg["channel_id"] == "D082N3LR5D4"
        assert msg["channel_name"] == "DM with Dimitri Georgi"
        assert msg["channel_type"] == "im"

    async def test_messages_mpim_labeled_as_mpim(self, mock_ctx):
        """Group DMs already return a synthesized ``mpdm-...`` name; the
        dispatcher just tags them ``channel_type='mpim'`` (issue #21).
        """
        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {"messages": {"matches": [
                {"channel": {"id": "G123", "name": "mpdm-alice--bob--carol-1",
                             "is_mpim": True},
                 "user": "U1", "text": "hi", "ts": "1.0", "permalink": "https://x"},
            ], "total": 1}}
            result = await _slack_search_impl(
                mock_ctx, query="hello", count=5, sort="timestamp", search_type="messages",
            )

        msg = _parse(result)["messages"][0]
        assert msg["channel_name"] == "mpdm-alice--bob--carol-1"
        assert msg["channel_type"] == "mpim"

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
