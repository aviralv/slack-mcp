"""Dispatcher tests for slack_read."""

import json
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

from slack_mcp.intent.reads import _slack_read_impl
from slack_mcp.intent.schemas import ReadChannel, ReadChannels, ReadThread


def _parse(raw: str) -> dict:
    return json.loads(
        raw.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n")[1]
        .split("\n[END UNTRUSTED CONTENT")[0]
    )


class TestSlackReadChannel:
    async def test_minimal_call(self, mock_ctx):
        payload = ReadChannel(source="channel", channel="C001", limit=5)

        async def fake_call(auth, config, method, **kwargs):
            if method == "conversations.history":
                return {"messages": [
                    {"user": "U1", "text": "hi", "ts": "1.0"},
                ], "has_more": False}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Alice"}}}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_read_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["type"] == "messages"
        assert data["channel_id"] == "C001"
        assert len(data["messages"]) == 1
        assert data["messages"][0]["text"] == "hi"
        assert datetime.fromisoformat(data["messages"][0]["ts_iso"]).utcoffset() is not None
        assert data.get("next_cursor") is None

    async def test_passes_oldest_latest_cursor(self, mock_ctx):
        payload = ReadChannel(
            source="channel", channel="C001", limit=10,
            oldest="1d", latest="2026-01-01",
            cursor="channel:abc123",
        )

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {"messages": [], "has_more": False}
            await _slack_read_impl(mock_ctx, payload)

        kwargs = mock_call.call_args[1]
        assert kwargs["channel"] == "C001"
        assert kwargs["limit"] == "10"
        assert "oldest" in kwargs
        assert kwargs["cursor"] == "abc123"  # the "channel:" prefix is stripped

    async def test_has_more_returns_next_cursor(self, mock_ctx):
        payload = ReadChannel(source="channel", channel="C001")

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {
                "messages": [{"user": "U1", "text": "x", "ts": "1.0"}],
                "has_more": True,
                "response_metadata": {"next_cursor": "next_token"},
            }
            result = await _slack_read_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["next_cursor"] == "channel:next_token"

    async def test_cross_source_cursor_rejected(self, mock_ctx):
        """Cursor for source=thread shouldn't be accepted for source=channel."""
        payload = ReadChannel(
            source="channel", channel="C001",
            cursor="thread:wrong_token",
        )

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock):
            with pytest.raises(ValueError, match="different source"):
                await _slack_read_impl(mock_ctx, payload)

    async def test_channel_name_resolves_before_history(self, mock_ctx):
        payload = ReadChannel(source="channel", channel="#engineering", limit=5)

        async def fake_call(auth, config, method, **kwargs):
            if method == "conversations.list":
                return {"channels": [{"id": "CENG", "name": "engineering"}]}
            if method == "conversations.history":
                assert kwargs["channel"] == "CENG"
                return {"messages": []}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_read_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["channel_id"] == "CENG"

    async def test_unknown_channel_name_raises_clear_error(self, mock_ctx):
        from fastmcp.exceptions import ToolError

        payload = ReadChannel(source="channel", channel="#missing", limit=5)

        async def fake_call(auth, config, method, **kwargs):
            if method == "conversations.list":
                return {"channels": []}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            with pytest.raises(ToolError, match="Could not resolve channel name"):
                await _slack_read_impl(mock_ctx, payload)

    async def test_user_id_resolves_to_dm_before_history(self, mock_ctx):
        payload = ReadChannel(source="channel", channel="U123456789", limit=5)

        async def fake_call(auth, config, method, **kwargs):
            if method == "conversations.open":
                return {"channel": {"id": "D123"}}
            if method == "conversations.history":
                assert kwargs["channel"] == "D123"
                return {"messages": []}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_read_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["channel_id"] == "D123"


class TestSlackReadChannels:
    async def test_parallel_fetch_per_channel(self, mock_ctx):
        payload = ReadChannels(
            source="channels", channels=["C001", "C002", "C003"],
            limit_per_channel=10,
        )

        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc", "d")

        history_calls: list[str] = []

        async def fake_api(method, **kwargs):
            if method == "conversations.history":
                ch = kwargs.get("channel", "")
                history_calls.append(ch)
                return {"messages": [
                    {"user": "U1", "text": f"in {ch}", "ts": "1.0"},
                ]}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Alice"}}}
            if method == "conversations.info":
                return {"channel": {"name": kwargs.get("channel", "")}}
            return {}

        with patch("slack_mcp.intent.reads.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await _slack_read_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["type"] == "messages_by_channel"
        assert set(data["channels"].keys()) == {"C001", "C002", "C003"}
        assert datetime.fromisoformat(
            data["channels"]["C001"]["messages"][0]["ts_iso"]
        ).utcoffset() is not None
        assert sorted(history_calls) == ["C001", "C002", "C003"]
        # Every entry carries an explicit channel_type — these are regular
        # channels (no is_im / is_mpim flags in the mocked conversations.info).
        for entry in data["channels"].values():
            assert entry["channel_type"] == "channel"

    async def test_channel_type_im_and_mpim(self, mock_ctx):
        """messages_by_channel entries carry the right channel_type for
        DMs (is_im) and group DMs (is_mpim), not just regular channels.
        """
        payload = ReadChannels(
            source="channels", channels=["D001", "G001", "C001"],
            limit_per_channel=5,
        )

        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc", "d")

        async def fake_api(method, **kwargs):
            if method == "conversations.history":
                return {"messages": []}
            if method == "conversations.info":
                cid = kwargs.get("channel", "")
                if cid == "D001":
                    return {"channel": {"is_im": True, "user": "U999"}}
                if cid == "G001":
                    return {"channel": {"is_mpim": True, "name": "mpdm-a--b--c-1"}}
                return {"channel": {"name": "general"}}
            return {}

        with patch("slack_mcp.intent.reads.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await _slack_read_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["channels"]["D001"]["channel_type"] == "im"
        assert data["channels"]["G001"]["channel_type"] == "mpim"
        assert data["channels"]["C001"]["channel_type"] == "channel"

    async def test_chunks_above_ten_channels(self, mock_ctx):
        channels = [f"C{i:03d}" for i in range(15)]
        payload = ReadChannels(source="channels", channels=channels)

        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc", "d")

        async def fake_api(method, **kwargs):
            if method == "conversations.history":
                return {"messages": []}
            if method == "conversations.info":
                return {"channel": {"name": "x"}}
            return {}

        with patch("slack_mcp.intent.reads.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await _slack_read_impl(mock_ctx, payload)

        data = _parse(result)
        assert len(data["channels"]) == 15


class TestSlackReadThread:
    async def test_returns_parent_plus_replies(self, mock_ctx):
        payload = ReadThread(source="thread", channel="C001", thread_ts="100.0")

        async def fake_call(auth, config, method, **kwargs):
            if method == "conversations.replies":
                return {"messages": [
                    {"user": "U1", "text": "parent", "ts": "100.0"},
                    {"user": "U2", "text": "reply 1", "ts": "100.5"},
                    {"user": "U1", "text": "reply 2", "ts": "100.7"},
                ]}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Alice"}}}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_read_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["type"] == "thread"
        assert data["channel_id"] == "C001"
        assert data["thread_ts"] == "100.0"
        assert len(data["messages"]) == 3
        assert datetime.fromisoformat(data["messages"][0]["ts_iso"]).utcoffset() is not None


class TestSlackReadLink:
    async def test_simple_message(self, mock_ctx):
        from slack_mcp.intent.schemas import ReadLink
        payload = ReadLink(
            source="link",
            url="https://leanix.slack.com/archives/C0A28Q1BUR1/p1772719559214009",
        )

        async def fake_call(auth, config, method, **kwargs):
            if method == "conversations.history":
                return {"messages": [
                    {"user": "U1", "text": "permalinked msg", "ts": "1772719559.214009"},
                ]}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Alice"}}}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_read_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["type"] == "linked_message"
        assert data["message"]["text"] == "permalinked msg"
        assert datetime.fromisoformat(data["message"]["ts_iso"]).utcoffset() is not None
        assert datetime.fromisoformat(data["ts_iso"]).utcoffset() is not None  # top-level anchor
        assert data["thread"] is None

    async def test_threaded_message_returns_thread(self, mock_ctx):
        from slack_mcp.intent.schemas import ReadLink
        payload = ReadLink(
            source="link",
            url="https://leanix.slack.com/archives/C0A28Q1BUR1/p1772719559214009",
        )

        async def fake_call(auth, config, method, **kwargs):
            if method == "conversations.history":
                return {"messages": [
                    {"user": "U1", "text": "parent", "ts": "1772719559.214009",
                     "thread_ts": "1772719559.214009", "reply_count": 2},
                ]}
            if method == "conversations.replies":
                return {"messages": [
                    {"user": "U1", "text": "parent", "ts": "1772719559.214009"},
                    {"user": "U2", "text": "reply", "ts": "1772719600.000000"},
                ]}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Alice"}}}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_read_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["type"] == "linked_message"
        assert data["thread"] is not None
        assert len(data["thread"]) == 2

    async def test_invalid_url_raises(self, mock_ctx):
        from slack_mcp.intent.schemas import ReadLink
        from fastmcp.exceptions import ToolError
        payload = ReadLink(source="link", url="https://example.com/not-slack")

        with pytest.raises(ToolError):
            await _slack_read_impl(mock_ctx, payload)

    async def test_thread_reply_permalink_resolves(self, mock_ctx):
        """Permalink with ?thread_ts= points to a reply, not a top-level msg.

        Regression: pre-fix, the dispatcher only called conversations.history
        (which doesn't return replies), so it returned message=null. Now it
        detects thread_ts in the URL, calls conversations.replies, and finds
        the matching reply by ts.
        """
        from slack_mcp.intent.schemas import ReadLink
        # Reply ts != thread parent ts; URL carries thread_ts param
        payload = ReadLink(
            source="link",
            url="https://leanix.slack.com/archives/C001/p1780410921662109?thread_ts=1780401851.763679&cid=C001",
        )

        history_calls: list[str] = []

        async def fake_call(auth, config, method, **kwargs):
            if method == "conversations.history":
                history_calls.append(method)
                return {"messages": []}  # would be empty for a reply
            if method == "conversations.replies":
                return {"messages": [
                    {"user": "U1", "text": "parent", "ts": "1780401851.763679"},
                    {"user": "U2", "text": "earlier reply", "ts": "1780402000.000000"},
                    {"user": "U2", "text": "the reply we want",
                     "ts": "1780410921.662109"},
                ]}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Alice"}}}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_read_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["type"] == "linked_message"
        assert data["message"] is not None
        assert data["message"]["text"] == "the reply we want"
        assert data["message"]["ts"] == "1780410921.662109"
        # The full thread should be present (3 messages)
        assert data["thread"] is not None
        assert len(data["thread"]) == 3
        # And we should NOT have called conversations.history (skip the unnecessary roundtrip)
        assert history_calls == []

    async def test_thread_reply_permalink_not_in_thread_returns_null(self, mock_ctx):
        """Edge case: URL claims thread_ts but the reply ts isn't in that thread."""
        from slack_mcp.intent.schemas import ReadLink
        payload = ReadLink(
            source="link",
            url="https://leanix.slack.com/archives/C001/p9999999999999999?thread_ts=1780401851.763679",
        )

        async def fake_call(auth, config, method, **kwargs):
            if method == "conversations.replies":
                return {"messages": [
                    {"user": "U1", "text": "parent", "ts": "1780401851.763679"},
                ]}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_read_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["message"] is None
        assert data["thread"] is None


# ─── Issue #29: slack_read must not drop attachments/files ─────────────
#
# Reproducer: Slack's "Forward this message" UI transports the quoted
# content in `attachments[]` with `is_msg_unfurl=True`, NOT in `.text`.
# The four inline dict-builders previously emitted only
# {ts, user_id, user_name, text, ...} — silently dropping attachments
# and files. Every consumer of slack_read saw the added-by-forwarder
# text ("What do you think?") with zero context about what was quoted.
#
# The fixtures below shape a real conversations.history payload
# (captured 2026-07-01 from the mpdm channel named in the issue) into
# minimal-but-representative test inputs. Coverage: all four
# _slack_read_impl variants (ReadChannel, ReadChannels, ReadThread,
# ReadLink) — each must round-trip attachments+files through JSON out.


# Minimal shape mirroring a Slack "Forward this message" attachment
_FORWARDED_ATTACHMENT = {
    "is_msg_unfurl": True,
    "is_share": True,
    "author_id": "U04LD7K4KAT",
    "author_name": "Gerrit Mewes",
    "channel_id": "D07V40BG85R",
    "text": "Hey Bawa - what would be the scope of the intro meeting?",
    "fallback": "[July 1st, 2026 8:40 AM] gerrit.mewes: Hey Bawa - what would be the scope…",
    "from_url": "https://leanix.slack.com/archives/D07V40BG85R/p1782888025328189",
}

_FORWARDED_MSG = {
    "user": "U0758FZ12T1",
    "text": "What do you think?",
    "ts": "1782889639.716979",
    "attachments": [_FORWARDED_ATTACHMENT],
}

_MSG_WITH_FILE = {
    "user": "U1",
    "text": "Here's the deck",
    "ts": "1782890000.000000",
    "files": [{"id": "F999", "name": "deck.pdf", "filetype": "pdf", "size": 51200}],
}


class TestReadEmitsAttachmentsAndFiles:
    """Issue #29 — attachments+files must survive the JSON round-trip
    through every slack_read variant."""

    async def test_channel_variant_surfaces_forwarded_attachment(self, mock_ctx):
        payload = ReadChannel(source="channel", channel="C07UGD70A0G", limit=5)

        async def fake_call(auth, config, method, **kwargs):
            if method == "conversations.history":
                return {"messages": [_FORWARDED_MSG], "has_more": False}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Bawa"}}}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_read_impl(mock_ctx, payload)

        data = _parse(result)
        msg = data["messages"][0]
        assert msg["text"] == "What do you think?"
        assert "attachments" in msg, "slack_read must not drop attachments (issue #29)"
        att = msg["attachments"][0]
        assert att["is_msg_unfurl"] is True
        assert att["author_name"] == "Gerrit Mewes"
        assert att["text"].startswith("Hey Bawa")
        assert att["from_url"].startswith("https://leanix.slack.com/archives/")

    async def test_channel_variant_surfaces_files(self, mock_ctx):
        payload = ReadChannel(source="channel", channel="C001", limit=5)

        async def fake_call(auth, config, method, **kwargs):
            if method == "conversations.history":
                return {"messages": [_MSG_WITH_FILE], "has_more": False}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Alice"}}}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_read_impl(mock_ctx, payload)

        data = _parse(result)
        msg = data["messages"][0]
        assert msg["files"] == [
            {"id": "F999", "name": "deck.pdf", "filetype": "pdf", "size": 51200}
        ]

    async def test_channels_variant_surfaces_forwarded_attachment(self, mock_ctx):
        payload = ReadChannels(
            source="channels", channels=["C07UGD70A0G"],
            limit_per_channel=5,
        )
        auth = mock_ctx.request_context.lifespan_context["auth"]
        auth.get_credentials.return_value = ("xoxc", "d")

        async def fake_api(method, **kwargs):
            if method == "conversations.history":
                return {"messages": [_FORWARDED_MSG]}
            if method == "conversations.info":
                return {"channel": {"name": "mpdm-x"}}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Bawa"}}}
            return {}

        with patch("slack_mcp.intent.reads.SlackClient") as MockClient:
            client_instance = AsyncMock()
            client_instance.api_call = AsyncMock(side_effect=fake_api)
            MockClient.return_value.__aenter__ = AsyncMock(return_value=client_instance)
            MockClient.return_value.__aexit__ = AsyncMock(return_value=False)

            result = await _slack_read_impl(mock_ctx, payload)

        data = _parse(result)
        msg = data["channels"]["C07UGD70A0G"]["messages"][0]
        assert "attachments" in msg, "slack_read source='channels' must not drop attachments"
        assert msg["attachments"][0]["author_name"] == "Gerrit Mewes"

    async def test_thread_variant_surfaces_forwarded_attachment(self, mock_ctx):
        from slack_mcp.intent.schemas import ReadThread
        payload = ReadThread(
            source="thread", channel="C001", thread_ts="1782889639.716979",
        )

        async def fake_call(auth, config, method, **kwargs):
            if method == "conversations.replies":
                return {"messages": [_FORWARDED_MSG]}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Bawa"}}}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_read_impl(mock_ctx, payload)

        data = _parse(result)
        msg = data["messages"][0]
        assert "attachments" in msg, "slack_read source='thread' must not drop attachments"
        assert msg["attachments"][0]["is_msg_unfurl"] is True

    async def test_link_variant_surfaces_forwarded_attachment(self, mock_ctx):
        from slack_mcp.intent.schemas import ReadLink
        payload = ReadLink(
            source="link",
            url="https://leanix.slack.com/archives/C07UGD70A0G/p1782889639716979",
        )

        async def fake_call(auth, config, method, **kwargs):
            if method == "conversations.history":
                return {"messages": [_FORWARDED_MSG]}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Bawa"}}}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_read_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["message"] is not None
        assert "attachments" in data["message"], "slack_read source='link' must not drop attachments"
        assert data["message"]["attachments"][0]["author_name"] == "Gerrit Mewes"

    async def test_regression_no_attachments_key_when_none(self, mock_ctx):
        """Messages without attachments/files should not gain an empty key —
        the filter contract is 'omit when absent' (matches
        _format_messages_json behaviour)."""
        payload = ReadChannel(source="channel", channel="C001", limit=5)

        async def fake_call(auth, config, method, **kwargs):
            if method == "conversations.history":
                return {"messages": [
                    {"user": "U1", "text": "plain message", "ts": "1.0"}
                ], "has_more": False}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Alice"}}}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_read_impl(mock_ctx, payload)

        data = _parse(result)
        msg = data["messages"][0]
        assert "attachments" not in msg
        assert "files" not in msg

    async def test_channel_variant_unescapes_text(self, mock_ctx):
        """rich_text_quote content is folded by Slack into `.text` as
        `&gt; ` prefixed lines — verify slack_read decodes to `> `."""
        payload = ReadChannel(source="channel", channel="C001", limit=5)

        async def fake_call(auth, config, method, **kwargs):
            if method == "conversations.history":
                return {"messages": [
                    {
                        "user": "U1",
                        "text": "Reply text\n&gt; original line one\n&gt; original line two",
                        "ts": "1.0",
                    }
                ], "has_more": False}
            if method == "users.info":
                return {"user": {"profile": {"real_name": "Alice"}}}
            return {}

        with patch("slack_mcp.intent.reads._slack_call", new_callable=AsyncMock, side_effect=fake_call):
            result = await _slack_read_impl(mock_ctx, payload)

        data = _parse(result)
        text = data["messages"][0]["text"]
        assert "> original line one" in text
        assert "&gt;" not in text
