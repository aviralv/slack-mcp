"""Dispatcher tests for slack_react."""

import json
from unittest.mock import AsyncMock, patch

import pytest

from slack_mcp.intent.schemas import ReactAdd, ReactRemove
from slack_mcp.intent.writes import _slack_react_impl


def _parse(raw: str) -> dict:
    return json.loads(
        raw.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n")[1]
        .split("\n[END UNTRUSTED CONTENT")[0]
    )


class TestSlackReactImpl:
    async def test_add_calls_reactions_add(self, mock_ctx):
        payload = ReactAdd(
            action="add",
            channel="C001",
            timestamp="1234567890.123",
            name="thumbsup",
        )

        with patch("slack_mcp.intent.writes._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {"ok": True}
            result = await _slack_react_impl(mock_ctx, payload)

        assert mock_call.call_args[0][2] == "reactions.add"
        assert mock_call.call_args[1]["channel"] == "C001"
        assert mock_call.call_args[1]["name"] == "thumbsup"
        data = _parse(result)
        assert data["type"] == "reaction_added"
        assert data["channel_id"] == "C001"
        assert data["ts"] == "1234567890.123"
        assert data["name"] == "thumbsup"

    async def test_remove_calls_reactions_remove(self, mock_ctx):
        payload = ReactRemove(
            action="remove",
            channel="C001",
            timestamp="1234567890.123",
            name="thumbsup",
        )

        with patch("slack_mcp.intent.writes._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {"ok": True}
            result = await _slack_react_impl(mock_ctx, payload)

        assert mock_call.call_args[0][2] == "reactions.remove"
        data = _parse(result)
        assert data["type"] == "reaction_removed"
