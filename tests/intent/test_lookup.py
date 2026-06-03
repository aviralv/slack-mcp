"""Dispatcher tests for slack_lookup."""

import json
from unittest.mock import AsyncMock, patch

import pytest

from slack_mcp.intent.reads import _slack_lookup_impl
from slack_mcp.intent.schemas import LookupChannel, LookupUser


def _parse(raw: str) -> dict:
    return json.loads(
        raw.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n")[1]
        .split("\n[END UNTRUSTED CONTENT")[0]
    )


class TestSlackLookupUser:
    async def test_resolves_user_to_dm_channel(self, mock_ctx):
        payload = LookupUser(type="user", query="Alice")

        async def fake_call(auth, config, method, **kwargs):
            if method == "stars.list":
                return {"items": [{
                    "type": "im",
                    "channel": {"id": "D001", "user": "U001"},
                }]}
            if method == "users.info":
                return {"user": {
                    "id": "U001",
                    "profile": {
                        "real_name": "Alice Test",
                        "display_name": "alice",
                        "email": "alice@example.com",
                        "title": "PM",
                    },
                }}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_lookup_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["type"] == "user"
        assert data["user_id"] == "U001"
        assert data["dm_channel_id"] == "D001"
        assert data["profile"]["real_name"] == "Alice Test"

    async def test_no_match_returns_null(self, mock_ctx):
        payload = LookupUser(type="user", query="Zzzzz")

        async def fake_call(auth, config, method, **kwargs):
            if method in ("stars.list", "conversations.list", "users.list"):
                return {"items": [], "channels": [], "members": []}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_lookup_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["type"] == "user"
        assert data["user_id"] is None


class TestSlackLookupChannel:
    async def test_resolves_channel_name_to_id(self, mock_ctx):
        payload = LookupChannel(type="channel", query="engineering")

        async def fake_call(auth, config, method, **kwargs):
            if method == "search.messages":
                return {"messages": {"matches": [
                    {"channel": {"id": "C001", "name": "engineering"}},
                ]}}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_lookup_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["type"] == "channel"
        assert data["channel_id"] == "C001"
        assert data["name"] == "engineering"


class TestSlackLookupUsers:
    async def test_returns_multiple_matches(self, mock_ctx):
        from slack_mcp.intent.schemas import LookupUsers
        payload = LookupUsers(type="users", query="Alice", limit=10)

        async def fake_call(auth, config, method, **kwargs):
            if method == "users.list":
                return {"members": [
                    {"id": "U1", "profile": {"real_name": "Alice One", "display_name": "alice"}},
                    {"id": "U2", "profile": {"real_name": "Alice Two", "display_name": "alice2"}},
                    {"id": "U3", "profile": {"real_name": "Bob", "display_name": "bob"}},
                ]}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_lookup_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["type"] == "users"
        assert len(data["matches"]) == 2
        ids = [m["user_id"] for m in data["matches"]]
        assert "U1" in ids and "U2" in ids


class TestSlackLookupChannels:
    async def test_returns_multiple_channel_matches(self, mock_ctx):
        from slack_mcp.intent.schemas import LookupChannels
        payload = LookupChannels(type="channels", query="team", limit=10)

        async def fake_call(auth, config, method, **kwargs):
            if method == "conversations.list":
                return {"channels": [
                    {"id": "C1", "name": "team-alpha", "is_member": True},
                    {"id": "C2", "name": "team-beta", "is_member": False},
                    {"id": "C3", "name": "general", "is_member": True},
                ]}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_lookup_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["type"] == "channels"
        assert len(data["matches"]) == 2
        names = [m["name"] for m in data["matches"]]
        assert "team-alpha" in names
