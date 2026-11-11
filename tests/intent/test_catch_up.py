"""Tests for slack_catch_up in the intent module.

The full slack_catch_up test suite (17 tests) lives in
tests/test_tools.py::TestSlackCatchUp and tests the legacy registration.
Those tests stay green through Task 14 (server cutover) by virtue of
calling _capture_tools() which registers the legacy `slack_catch_up`.

Task 15 deletes test_tools.py once the legacy code is gone in Task 17.

DEFERRED: a DM-reaction fix was proposed in the PoC synthesis but the
original gap analysis was incorrect — when I DM someone and they react
without follow-up, my message remains the most recent (last_user == me)
and the existing dispatcher correctly treats it as resolved.

If a real gap surfaces during distribution, file as a separate issue.
"""

from slack_mcp.intent.reads import _ThreadResolution

import json
from datetime import datetime

import pytest


class TestThreadResolution:
    """Issue #9: 429 candidates were silently dropped from
    unresolved_mentions, with a raw httpx exception string in
    summary.errors[]. The fix routes through a typed _ThreadResolution
    so the loop downstream can pattern-match cleanly.
    """

    def test_ok_carries_messages(self):
        res = _ThreadResolution("ok", [{"text": "hi"}])
        assert res.status == "ok"
        assert res.messages == [{"text": "hi"}]
        assert res.retry_after_s is None

    def test_unverified_rate_limited_carries_retry_after(self):
        res = _ThreadResolution("unverified_rate_limited", None, retry_after_s=30)
        assert res.status == "unverified_rate_limited"
        assert res.messages is None
        assert res.retry_after_s == 30

    def test_unverified_error_distinct_from_rate_limited(self):
        # Non-429 errors are a distinct unverified result; the dispatcher
        # retains known requests rather than treating failed verification
        # as resolution or an all-clear.
        res = _ThreadResolution("unverified_error", None)
        assert res.status == "unverified_error"
        assert res.messages is None
        assert res.retry_after_s is None


class TestUntilUpperBound:
    """Issue #18: `until` adds an exclusive upper bound so historical
    fixtures don't bleed in messages from after the recording cutoff.
    """

    async def test_since_after_until_raises(self, mock_ctx):
        from fastmcp.exceptions import ToolError

        from slack_mcp.intent.reads import _slack_catch_up_impl

        with pytest.raises(ToolError, match="must be earlier than"):
            await _slack_catch_up_impl(
                mock_ctx,
                since="2026-06-13T00:00:00Z",
                until="2026-06-12T00:00:00Z",
            )

    async def test_until_equal_to_since_raises(self, mock_ctx):
        # Same instant on both bounds → empty window. Reject loudly.
        from fastmcp.exceptions import ToolError

        from slack_mcp.intent.reads import _slack_catch_up_impl

        with pytest.raises(ToolError, match="must be earlier than"):
            await _slack_catch_up_impl(
                mock_ctx,
                since="2026-06-12T00:00:00Z",
                until="2026-06-12T00:00:00Z",
            )

    async def test_unparseable_until_raises(self, mock_ctx):
        from fastmcp.exceptions import ToolError

        from slack_mcp.intent.reads import _slack_catch_up_impl

        with pytest.raises(ToolError, match="`until` did not resolve to a numeric timestamp"):
            await _slack_catch_up_impl(
                mock_ctx,
                since="2026-06-12T00:00:00Z",
                until="not-a-time",
            )


class TestChannelActivityReadStateFilter:
    """Issue #23: when ``until`` is set, the channel-activity surface must
    broaden to every member channel so historical replays are deterministic.

    The actual failure mode is subtle: `stars.list` is effectively dead
    for many users post-2024, so `starred_ch_ids` is usually empty. That
    means the default pool collapses to current-unread-only — and a
    channel that was active on day D but has since been read silently
    disappears from a `until=D+1` replay.

    Without ``until`` (the live morning case), the read-state filter
    stays — already-handled channels do not belong in a briefing.
    """

    @staticmethod
    def _make_fake_api(history_calls):
        """Stub Slack API. Two member channels:
          - C-MEMBER-READ: member, unread_count=0 (read, no mentions)
          - C-MEMBER-UNREAD: member, unread_count=5 (unread)
        Empty stars (the realistic post-2024 case). The failure mode is
        whether C-MEMBER-READ surfaces despite being read.
        """
        async def fake_api(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "UME"}
            if method == "usergroups.list":
                return {"usergroups": []}
            if method == "stars.list":
                return {"items": []}  # stars.list dead in practice
            if method == "users.conversations":
                return {"channels": [
                    {"id": "C-MEMBER-READ", "unread_count": 0},
                    {"id": "C-MEMBER-UNREAD", "unread_count": 5, "is_im": False},
                ]}
            if method == "search.messages":
                return {"messages": {"matches": []}}
            if method == "conversations.history":
                ch = kwargs.get("channel", "")
                history_calls.append(ch)
                return {"messages": [
                    {"user": "UME", "text": f"in {ch}", "ts": "1782200000.000"},
                ]}
            if method == "conversations.info":
                cid = kwargs.get("channel", "")
                return {"channel": {"id": cid, "name": cid.lower()}}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Test User"}}}
            return {}
        return fake_api

    async def test_until_set_includes_read_member_channels(self, mock_ctx):
        """With ``until`` set, every member channel is in the pool — even
        the read one with no mentions, no stars, and zero unread count.
        This is the deterministic-replay path: don't drop channels that
        were active in the window just because they're read now.
        """
        from unittest.mock import AsyncMock, patch

        from slack_mcp.intent.reads import _slack_catch_up_impl

        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc", "d")

        history_calls: list[str] = []
        fake_api = self._make_fake_api(history_calls)

        with patch("slack_mcp.intent.reads.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await _slack_catch_up_impl(
                mock_ctx,
                since="2026-06-12T00:00:00Z",
                until="2026-06-13T00:00:00Z",
                format="json",
            )

        assert "C-MEMBER-READ" in history_calls
        assert "C-MEMBER-UNREAD" in history_calls
        # channel-activity messages carry a self-describing ISO timestamp
        payload = json.loads(
            result.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n")[1]
            .split("\n[END UNTRUSTED CONTENT")[0]
        )
        activity_msgs = [
            m for ch in payload["channel_activity"].values() for m in ch["messages"]
        ]
        assert activity_msgs, "expected channel activity in this fixture"
        assert all(
            datetime.fromisoformat(m["ts_iso"]).utcoffset() is not None
            for m in activity_msgs
        )

    async def test_until_none_excludes_read_member_channels(self, mock_ctx):
        """Without ``until``, the live-morning read-state filter applies —
        the read channel is excluded; only the unread one surfaces. This
        is the correct briefing filter (no one wants already-handled
        channels in their morning briefing).
        """
        from unittest.mock import AsyncMock, patch

        from slack_mcp.intent.reads import _slack_catch_up_impl

        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc", "d")

        history_calls: list[str] = []
        fake_api = self._make_fake_api(history_calls)

        with patch("slack_mcp.intent.reads.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            await _slack_catch_up_impl(
                mock_ctx,
                since="2026-06-12T00:00:00Z",
                format="json",
            )

        assert "C-MEMBER-READ" not in history_calls
        assert "C-MEMBER-UNREAD" in history_calls


class TestSlackCatchUpMaxResultSize:
    """Issue #31: without the ``anthropic/maxResultSizeChars`` annotation,
    Claude Code replaces oversized responses with a file reference before
    the LLM sees them. Any aggregating read tool can produce a payload
    over the default persist threshold on a busy day (multi-channel
    activity, dense search hits, N saved items), so every one of them
    declares its own ceiling.
    """

    @pytest.mark.parametrize(
        "tool_name",
        ["slack_read", "slack_search", "slack_saved", "slack_catch_up"],
    )
    async def test_read_tool_declares_max_result_size(self, tool_name):
        from fastmcp import FastMCP

        from slack_mcp.intent.reads import register_reads

        mcp = FastMCP("test")
        register_reads(mcp)

        by_name = {t.name: t for t in await mcp.list_tools()}
        assert tool_name in by_name
        meta = by_name[tool_name].meta or {}
        # 500,000 is the docs-stated hard ceiling; declaring anything below
        # it would still leave busy-day payloads silently truncated.
        assert meta.get("anthropic/maxResultSizeChars") == 500_000



class TestSlackCatchUpTimestampIso:
    """Issue #34: every catch-up JSON section carries a self-describing
    ``ts_iso`` (local ISO-8601 with offset) alongside the raw epoch ``ts``.

    Covers the inline builders that don't route through
    ``_format_messages_json``: unanswered DMs, unresolved mentions (both
    the resolved and the rate-limited branches), and the
    ``aggregate_threads`` channel-activity shape.
    """

    @staticmethod
    def _parse(raw: str) -> dict:
        return json.loads(
            raw.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n")[1]
            .split("\n[END UNTRUSTED CONTENT")[0]
        )

    async def test_dm_mention_and_aggregate_activity_carry_ts_iso(self, mock_ctx):
        from unittest.mock import AsyncMock, patch

        from slack_mcp.intent.reads import _slack_catch_up_impl

        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc", "d")

        TS = "1783000000.000"  # after since=2026-06-12, before now

        async def fake_api(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "UME"}
            if method == "usergroups.list":
                return {"usergroups": []}
            if method == "stars.list":
                return {"items": []}
            if method == "users.conversations":
                return {"channels": [
                    {"id": "D001", "is_im": True, "unread_count": 3},
                    {"id": "C-MEM", "unread_count": 2, "is_im": False},
                ]}
            if method == "search.messages":
                if kwargs.get("query", "").startswith("to:me"):
                    return {"messages": {"matches": [
                        {"channel": {"id": "C-MEM", "name": "team"},
                         "user": "UAUTHOR", "text": "<@UME> please review",
                         "ts": TS, "thread_ts": TS},
                    ]}}
                return {"messages": {"matches": []}}
            if method == "conversations.replies":
                return {"messages": [
                    {"user": "UAUTHOR", "text": "<@UME> please review", "ts": TS},
                ]}
            if method == "conversations.history":
                if kwargs.get("channel") == "D001":
                    return {"messages": [
                        {"user": "UOTHER", "text": "you around?", "ts": TS},
                    ]}
                return {"messages": [
                    {"user": "UAUTHOR", "text": "hello team", "ts": TS},
                ]}
            if method == "conversations.info":
                cid = kwargs.get("channel", "")
                return {"channel": {"id": cid, "name": cid.lower()}}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Test User"}}}
            return {}

        with patch("slack_mcp.intent.reads.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await _slack_catch_up_impl(
                mock_ctx,
                since="2026-06-12T00:00:00Z",
                aggregate_threads=True,
                format="json",
            )

        payload = self._parse(result)

        assert payload["unanswered_dms"], "fixture should produce an unanswered DM"
        assert datetime.fromisoformat(
            payload["unanswered_dms"][0]["ts_iso"]
        ).utcoffset() is not None

        assert payload["unresolved_mentions"], "fixture should produce an unresolved mention"
        assert payload["unresolved_mentions"][0]["resolution_status"] == "unresolved"
        assert datetime.fromisoformat(
            payload["unresolved_mentions"][0]["ts_iso"]
        ).utcoffset() is not None

        activity = [
            m for ch in payload["channel_activity"].values() for m in ch["messages"]
        ]
        assert activity, "fixture should produce channel activity"
        assert all(
            datetime.fromisoformat(m["ts_iso"]).utcoffset() is not None
            for m in activity
        )

    async def test_rate_limited_mention_carries_ts_iso(self, mock_ctx):
        import httpx
        from unittest.mock import AsyncMock, patch

        from slack_mcp.intent.reads import _slack_catch_up_impl

        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc", "d")

        TS = "1783000000.000"

        async def fake_api(method, **kwargs):
            if method == "auth.test":
                return {"user_id": "UME"}
            if method == "usergroups.list":
                return {"usergroups": []}
            if method == "stars.list":
                return {"items": []}
            if method == "users.conversations":
                return {"channels": [{"id": "C-MEM", "unread_count": 1, "is_im": False}]}
            if method == "search.messages":
                if kwargs.get("query", "").startswith("to:me"):
                    return {"messages": {"matches": [
                        {"channel": {"id": "C-MEM", "name": "team"},
                         "user": "UAUTHOR", "text": "<@UME> ping",
                         "ts": TS, "thread_ts": TS},
                    ]}}
                return {"messages": {"matches": []}}
            if method == "conversations.replies":
                req = httpx.Request("GET", "https://slack.com/api/conversations.replies")
                resp = httpx.Response(429, headers={"Retry-After": "30"}, request=req)
                raise httpx.HTTPStatusError("rate limited", request=req, response=resp)
            if method == "conversations.history":
                return {"messages": [{"user": "UAUTHOR", "text": "hi", "ts": TS}]}
            if method == "conversations.info":
                cid = kwargs.get("channel", "")
                return {"channel": {"id": cid, "name": cid.lower()}}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Test User"}}}
            return {}

        with patch("slack_mcp.intent.reads.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await _slack_catch_up_impl(
                mock_ctx,
                since="2026-06-12T00:00:00Z",
                format="json",
            )

        payload = self._parse(result)
        rate_limited = [
            m for m in payload["unresolved_mentions"]
            if m["resolution_status"] == "unverified_rate_limited"
        ]
        assert rate_limited, "fixture should produce a rate-limited mention"
        assert datetime.fromisoformat(rate_limited[0]["ts_iso"]).utcoffset() is not None
