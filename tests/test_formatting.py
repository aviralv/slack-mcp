"""Tests for message formatting helpers in slack_mcp.intent._helpers.

These test the pure-function helpers (_format_attachments, _format_files_inline,
_format_message, _format_messages_json, _wrap_untrusted) without needing a live
Slack API connection.
"""

import pytest

from slack_mcp.intent._helpers import (
    _attachments_json,
    _files_json,
    _format_attachments,
    _format_files_inline,
    _format_message,
    _format_messages_json,
    _unescape_slack_text,
    _wrap_untrusted,
)


# ─── _format_attachments ───────────────────────────────────────────────


class TestFormatAttachments:
    def test_forwarded_message_with_all_fields(self):
        att = {
            "is_msg_unfurl": True,
            "channel_name": "general",
            "author_name": "Alice",
            "text": "Hello from the other side",
            "from_url": "https://slack.com/archives/C123/p456",
        }
        result = _format_attachments([att])
        assert "[Forwarded from #general by Alice]" in result
        assert "> Hello from the other side" in result
        assert "> _(https://slack.com/archives/C123/p456)_" in result

    def test_forwarded_message_minimal(self):
        """Forwarded message detected via from_url alone, no channel/author."""
        att = {
            "from_url": "https://slack.com/archives/C123/p456",
            "text": "Just the text",
        }
        result = _format_attachments([att])
        assert result.startswith("[Forwarded]")
        assert "> Just the text" in result

    def test_forwarded_message_truncates_long_text(self):
        att = {
            "is_msg_unfurl": True,
            "text": "A" * 500,
        }
        result = _format_attachments([att])
        assert "\u2026" in result
        # The truncated text should be ~300 chars + ellipsis
        lines = result.split("\n")
        quoted_line = [l for l in lines if l.startswith(">")][0]
        # "> " prefix (2 chars) + 300 chars + ellipsis (1 char) = 303
        assert len(quoted_line) == 303

    def test_link_unfurl_with_service_and_title(self):
        att = {
            "service_name": "GitHub",
            "title": "Fix login bug",
            "title_link": "https://github.com/org/repo/pull/42",
            "text": "This PR fixes the login timeout issue",
        }
        result = _format_attachments([att])
        assert "[GitHub: Fix login bug" in result
        assert "https://github.com/org/repo/pull/42]" in result
        assert "This PR fixes the login timeout issue" in result

    def test_link_unfurl_title_only(self):
        att = {
            "title": "Some Article",
            "title_link": "https://example.com/article",
        }
        result = _format_attachments([att])
        assert "[Some Article" in result
        assert "https://example.com/article]" in result

    def test_link_unfurl_truncates_long_description(self):
        att = {
            "service_name": "Confluence",
            "title": "Long Page",
            "text": "B" * 300,
        }
        result = _format_attachments([att])
        assert "\u2026" in result

    def test_generic_attachment_with_text(self):
        att = {"text": "Some fallback text here"}
        result = _format_attachments([att])
        assert "[Attachment: Some fallback text here]" == result

    def test_generic_attachment_uses_fallback(self):
        att = {"fallback": "A fallback value"}
        result = _format_attachments([att])
        assert "[Attachment: A fallback value]" == result

    def test_empty_attachment_skipped(self):
        """Attachments with no renderable content produce empty string."""
        att = {"color": "#FF0000"}
        result = _format_attachments([att])
        assert result == ""

    def test_multiple_attachments(self):
        atts = [
            {"is_msg_unfurl": True, "text": "forwarded msg", "author_name": "Bob"},
            {"service_name": "Jira", "title": "PROJ-123"},
            {"text": "generic note"},
        ]
        result = _format_attachments(atts)
        assert "[Forwarded" in result
        assert "[Jira: PROJ-123]" in result
        assert "[Attachment: generic note]" in result

    def test_empty_list(self):
        assert _format_attachments([]) == ""


# ─── _format_files_inline ──────────────────────────────────────────────


class TestFormatFilesInline:
    def test_single_file(self):
        files = [{"id": "F123", "name": "report.pdf", "filetype": "pdf", "size": 43008}]
        result = _format_files_inline(files)
        assert "**report.pdf**" in result
        assert "pdf" in result
        assert "42 KB" in result
        assert "`F123`" in result

    def test_multiple_files(self):
        files = [
            {"id": "F1", "name": "a.txt", "filetype": "txt", "size": 1024},
            {"id": "F2", "name": "b.png", "filetype": "png", "size": 204800},
        ]
        result = _format_files_inline(files)
        lines = result.strip().split("\n")
        assert len(lines) == 2

    def test_missing_fields_use_defaults(self):
        files = [{"size": 0}]
        result = _format_files_inline(files)
        assert "**unnamed**" in result
        assert "?" in result  # fallback filetype

    def test_empty_list(self):
        assert _format_files_inline([]) == ""


# ─── _wrap_untrusted ───────────────────────────────────────────────────


class TestWrapUntrusted:
    def test_wraps_content(self):
        result = _wrap_untrusted("Hello world")
        assert result.startswith("[BEGIN UNTRUSTED CONTENT FROM Slack]")
        assert result.endswith("[END UNTRUSTED CONTENT FROM Slack]")
        assert "Hello world" in result

    def test_preserves_content_exactly(self):
        content = "Line1\nLine2\n> quoted"
        result = _wrap_untrusted(content)
        assert content in result


# ─── _format_message ───────────────────────────────────────────────────


class TestFormatMessage:
    def test_basic_message(self):
        msg = {"user": "U123", "text": "Hello", "ts": "1700000000.000000"}
        result = _format_message(msg)
        assert "**U123**" in result
        assert "Hello" in result

    def test_user_resolution(self):
        msg = {"user": "U123", "text": "Hi", "ts": "1700000000.000000"}
        users = {"U123": "Alice"}
        result = _format_message(msg, users=users)
        assert "**Alice**" in result

    def test_thread_hint(self):
        msg = {
            "user": "U1",
            "text": "thread parent",
            "ts": "1700000000.000000",
            "thread_ts": "1700000000.000000",
            "reply_count": 3,
        }
        result = _format_message(msg)
        assert "3 replies" in result

    def test_no_thread_hint_when_disabled(self):
        msg = {
            "user": "U1",
            "text": "x",
            "ts": "1700000000.000000",
            "thread_ts": "1700000000.000000",
            "reply_count": 3,
        }
        result = _format_message(msg, show_thread_hint=False)
        assert "replies" not in result

    def test_reactions(self):
        msg = {
            "user": "U1",
            "text": "Good idea",
            "ts": "1700000000.000000",
            "reactions": [
                {"name": "+1", "users": ["U2", "U3"]},
                {"name": "eyes", "users": ["U4"]},
            ],
        }
        result = _format_message(msg)
        assert ":+1:" in result
        assert ":eyes: (1)" in result

    def test_attachments_appended(self):
        msg = {
            "user": "U1",
            "text": "Check this out",
            "ts": "1700000000.000000",
            "attachments": [
                {"is_msg_unfurl": True, "text": "forwarded content", "author_name": "Bob"},
            ],
        }
        result = _format_message(msg)
        assert "Check this out" in result
        assert "[Forwarded" in result
        assert "forwarded content" in result

    def test_files_appended(self):
        msg = {
            "user": "U1",
            "text": "Here's the file",
            "ts": "1700000000.000000",
            "files": [{"id": "F1", "name": "doc.pdf", "filetype": "pdf", "size": 10240}],
        }
        result = _format_message(msg)
        assert "Here's the file" in result
        assert "**doc.pdf**" in result

    def test_plain_message_no_extra_lines(self):
        """Messages without attachments/files should not have trailing empty blocks."""
        msg = {"user": "U1", "text": "Simple msg", "ts": "1700000000.000000"}
        result = _format_message(msg)
        assert "[Forwarded" not in result
        assert "[File:" not in result
        assert "[Attachment:" not in result


# ─── _format_messages_json ─────────────────────────────────────────────


class TestFormatMessagesJson:
    def test_basic_fields(self):
        msgs = [{"user": "U1", "text": "hi", "ts": "100.0"}]
        result = _format_messages_json(msgs)
        assert len(result) == 1
        assert result[0]["user_id"] == "U1"
        assert result[0]["text"] == "hi"
        assert result[0]["ts"] == "100.0"

    def test_includes_iso_alongside_raw_ts(self):
        from datetime import datetime
        msgs = [{"user": "U1", "text": "hi", "ts": "1700000000.000000"}]
        entry = _format_messages_json(msgs)[0]
        # raw epoch preserved, self-describing ISO added alongside
        assert entry["ts"] == "1700000000.000000"
        assert datetime.fromisoformat(entry["ts_iso"]).utcoffset() is not None

    def test_optional_fields_omitted_when_absent(self):
        msgs = [{"user": "U1", "text": "x", "ts": "1.0"}]
        result = _format_messages_json(msgs)
        entry = result[0]
        assert "thread_ts" not in entry
        assert "reply_count" not in entry
        assert "reactions" not in entry
        assert "attachments" not in entry
        assert "files" not in entry

    def test_attachments_in_json(self):
        msgs = [
            {
                "user": "U1",
                "text": "fwd",
                "ts": "1.0",
                "attachments": [
                    {
                        "is_msg_unfurl": True,
                        "author_name": "Bob",
                        "text": "original text",
                        "from_url": "https://slack.com/link",
                        "color": "#FF0000",  # should be filtered out
                    }
                ],
            }
        ]
        result = _format_messages_json(msgs)
        entry = result[0]
        assert "attachments" in entry
        att = entry["attachments"][0]
        assert att["is_msg_unfurl"] is True
        assert att["author_name"] == "Bob"
        assert att["text"] == "original text"
        assert "color" not in att  # non-allowlisted field

    def test_files_in_json(self):
        msgs = [
            {
                "user": "U1",
                "text": "file here",
                "ts": "1.0",
                "files": [
                    {"id": "F99", "name": "data.csv", "filetype": "csv", "size": 2048}
                ],
            }
        ]
        result = _format_messages_json(msgs)
        f = result[0]["files"][0]
        assert f["id"] == "F99"
        assert f["name"] == "data.csv"

    def test_empty_attachment_not_included(self):
        """Attachments with no text/fallback/title are filtered out."""
        msgs = [
            {
                "user": "U1",
                "text": "x",
                "ts": "1.0",
                "attachments": [{"color": "#000"}],
            }
        ]
        result = _format_messages_json(msgs)
        assert "attachments" not in result[0]


# ─── _unescape_slack_text ──────────────────────────────────────────────


class TestUnescapeSlackText:
    """Issue #29 — Slack transports `<`, `>`, `&` in user-typed text as
    `&lt;`, `&gt;`, `&amp;` to keep mention (`<@U…>`) and URL (`<http…>`)
    syntax parseable. The rendering surface has to decode back — most
    visibly for `rich_text_quote` blocks, which Slack folds into `.text`
    as `&gt; `-prefixed lines."""

    def test_bare_gt(self):
        assert _unescape_slack_text("&gt; quoted line") == "> quoted line"

    def test_bare_lt(self):
        assert _unescape_slack_text("a &lt; b") == "a < b"

    def test_bare_amp(self):
        assert _unescape_slack_text("A &amp; B") == "A & B"

    def test_multiple_in_one_string(self):
        assert _unescape_slack_text("&gt; 1 &lt; 2 &amp; 3") == "> 1 < 2 & 3"

    def test_amp_gt_is_single_pass(self):
        """`&amp;gt;` must decode to `&gt;` (literal), not `>` — otherwise
        a user who typed `&gt;` in composer would get their literal string
        silently rewritten to a blockquote marker. Regex sub in one pass
        prevents the double-decode a sequential .replace() would produce.
        """
        assert _unescape_slack_text("&amp;gt;") == "&gt;"
        assert _unescape_slack_text("&amp;lt;") == "&lt;"
        assert _unescape_slack_text("&amp;amp;") == "&amp;"

    def test_empty_and_none_safe(self):
        assert _unescape_slack_text("") == ""
        # Downstream callers pass msg.get("text", "") — the "" default
        # keeps us out of the truthy path, so the None branch isn't
        # exercised in practice, but the guard is worth having.
        assert _unescape_slack_text(None) is None  # type: ignore[arg-type]

    def test_non_slack_entities_untouched(self):
        """Other HTML entities are left alone — Slack only emits the three."""
        assert _unescape_slack_text("&quot;hi&quot;") == "&quot;hi&quot;"
        assert _unescape_slack_text("&nbsp;") == "&nbsp;"

    def test_format_message_unescapes_text(self):
        """_format_message applies the unescape to .text output."""
        msg = {
            "user": "U1",
            "text": "&gt; quoted line\nreply here",
            "ts": "1700000000.000000",
        }
        result = _format_message(msg)
        assert "> quoted line" in result
        assert "&gt;" not in result

    def test_format_messages_json_unescapes_text(self):
        """_format_messages_json applies the unescape to .text output."""
        msgs = [{"user": "U1", "text": "a &amp; b", "ts": "1.0"}]
        result = _format_messages_json(msgs)
        assert result[0]["text"] == "a & b"

    def test_format_attachments_unescapes_text(self):
        """_format_attachments unescapes attachment text (forwarded content
        can carry &gt; too — the fold-into-text pattern applies inside
        message_share attachments as well)."""
        att = {
            "is_msg_unfurl": True,
            "author_name": "Bob",
            "text": "quoting &gt; something",
        }
        result = _format_attachments([att])
        assert "> something" in result
        assert "&gt;" not in result


# ─── _attachments_json / _files_json (extracted helpers) ───────────────


class TestAttachmentsJson:
    """Extracted helper — used both by _format_messages_json and by
    slack_read's four inline dict-builders (issue #29). Keep the
    contract narrow so both call sites stay in sync."""

    def test_forwarded_message(self):
        result = _attachments_json([
            {
                "is_msg_unfurl": True,
                "author_name": "Gerrit",
                "channel_name": "team-nova",
                "text": "the quoted message",
                "from_url": "https://slack.com/archives/C1/p1",
            }
        ])
        assert len(result) == 1
        att = result[0]
        assert att["is_msg_unfurl"] is True
        assert att["author_name"] == "Gerrit"
        assert att["channel_name"] == "team-nova"
        assert att["text"] == "the quoted message"
        assert att["from_url"] == "https://slack.com/archives/C1/p1"

    def test_unescapes_attachment_text(self):
        """Same reasoning as _format_attachments: forwarded content can
        carry `&gt;` and needs decoding before it hits the consumer."""
        result = _attachments_json([
            {"is_msg_unfurl": True, "author_name": "Bob", "text": "line1\n&gt; line2"}
        ])
        assert result[0]["text"] == "line1\n> line2"

    def test_empty_attachment_filtered(self):
        """Attachments with no text/fallback/title dropped (matches the
        _format_attachments filter contract)."""
        assert _attachments_json([{"color": "#FF0000"}]) == []

    def test_falsy_keys_dropped(self):
        """Allowlisted fields with falsy values (empty string, None) are
        stripped from the output dict — same shape guarantee as before
        the extraction."""
        result = _attachments_json([
            {"text": "hi", "author_name": "", "service_name": None, "title": "T"}
        ])
        assert result[0] == {"text": "hi", "title": "T"}


class TestFilesJson:
    def test_shape(self):
        result = _files_json([
            {"id": "F1", "name": "a.pdf", "filetype": "pdf", "size": 42}
        ])
        assert result == [{"id": "F1", "name": "a.pdf", "filetype": "pdf", "size": 42}]

    def test_empty_list(self):
        assert _files_json([]) == []
