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


class TestSlackLookupUserById:
    """Issue #16: id-shaped queries route directly to users.info.

    Before this fix, slack_lookup({type:'user', query:'UQ2629UVD'}) did a
    name-substring search that had nothing to bite on, returning null —
    even though the id was a perfectly valid user. Inline mentions in
    slack_read bodies appear as <@UQ2629UVD>, so callers regularly arrive
    at slack_lookup with that exact shape.
    """

    async def test_user_id_resolves_via_users_info(self, mock_ctx):
        payload = LookupUser(type="user", query="UQ2629UVD")
        calls = []

        async def fake_call(auth, config, method, **kwargs):
            calls.append((method, kwargs))
            if method == "users.info":
                assert kwargs.get("user") == "UQ2629UVD"
                return {"user": {
                    "id": "UQ2629UVD",
                    "profile": {
                        "real_name": "Cassia Test",
                        "display_name": "cassia",
                        "email": "cassia@example.com",
                        "title": "Eng",
                    },
                }}
            if method == "conversations.open":
                return {"channel": {"id": "D-CASSIA"}}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_lookup_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["user_id"] == "UQ2629UVD"
        assert data["dm_channel_id"] == "D-CASSIA"
        assert data["profile"]["real_name"] == "Cassia Test"
        # Should NOT have hit stars.list / conversations.list / users.list —
        # the id-shaped fast path is the whole point.
        methods = [m for m, _ in calls]
        assert "users.info" in methods
        assert "users.list" not in methods

    async def test_mention_form_resolves(self, mock_ctx):
        # <@U...> is what callers copy verbatim from slack_read output.
        payload = LookupUser(type="user", query="<@UQ2629UVD>")

        async def fake_call(auth, config, method, **kwargs):
            if method == "users.info":
                assert kwargs.get("user") == "UQ2629UVD"
                return {"user": {
                    "id": "UQ2629UVD",
                    "profile": {"real_name": "Cassia Test"},
                }}
            if method == "conversations.open":
                return {"channel": {"id": "D-CASSIA"}}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_lookup_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["user_id"] == "UQ2629UVD"

    async def test_user_not_found_falls_through_to_name_search(self, mock_ctx):
        # If users.info raises user_not_found, the query happens to look
        # id-shaped but isn't a real id. Falling back to name-substring
        # search is the right behaviour (a name might match).
        from slack_mcp.slack_client import SlackAPIError
        payload = LookupUser(type="user", query="U987654321")
        calls = []

        async def fake_call(auth, config, method, **kwargs):
            calls.append(method)
            if method == "users.info":
                raise SlackAPIError("user_not_found", method)
            if method in ("stars.list", "conversations.list", "users.list"):
                return {"items": [], "channels": [], "members": []}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_lookup_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["user_id"] is None
        # The fallback was actually exercised (not short-circuited).
        assert "users.list" in calls or "stars.list" in calls

    async def test_auth_error_propagates_does_not_fall_through(self, mock_ctx):
        # Bare except Exception in the v1 plan would have swallowed this,
        # silently falling back to a name search that produces a wrong-shaped
        # null result. Auth/scope/rate-limit failures must surface.
        from slack_mcp.slack_client import SlackAPIError
        payload = LookupUser(type="user", query="UQ2629UVD")

        async def fake_call(auth, config, method, **kwargs):
            if method == "users.info":
                raise SlackAPIError("not_authed", method)
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            with pytest.raises(SlackAPIError) as e:
                await _slack_lookup_impl(mock_ctx, payload)
            assert e.value.error == "not_authed"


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
        # LookupChannel always resolves to a regular channel; types filter
        # excludes IMs and MPDMs.
        assert data["channel_type"] == "channel"

    async def test_no_match_returns_null(self, mock_ctx):
        payload = LookupChannel(type="channel", query="missing")

        async def fake_call(auth, config, method, **kwargs):
            if method == "search.messages":
                return {"messages": {"matches": []}}
            if method == "conversations.list":
                return {"channels": []}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_lookup_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["type"] == "channel"
        assert data["channel_id"] is None

    async def test_api_error_propagates(self, mock_ctx):
        from fastmcp.exceptions import ToolError
        from slack_mcp.slack_client import SlackAPIError

        payload = LookupChannel(type="channel", query="engineering")

        async def fake_call(auth, config, method, **kwargs):
            raise SlackAPIError("missing_scope", method)

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            with pytest.raises(ToolError) as e:
                await _slack_lookup_impl(mock_ctx, payload)
            assert "missing_scope" in str(e.value)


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
        # Each match carries channel_type='channel' — the conversations.list
        # call filters to public_channel,private_channel.
        assert all(m["channel_type"] == "channel" for m in data["matches"])
