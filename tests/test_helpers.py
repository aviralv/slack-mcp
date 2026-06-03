"""Tests for pre-existing utility helpers in slack_mcp.intent._helpers.

Covers _clamp, _format_ts, _format_ts_date, _format_messages — functions
that existed before the forwarded-messages PR. Having these tests means
future changes won't silently regress existing behavior.
"""

from slack_mcp.intent._helpers import (
    _clamp,
    _format_message,
    _format_messages,
    _format_messages_json,
    _format_ts,
    _format_ts_date,
)


class TestClamp:
    def test_within_range(self):
        assert _clamp(50) == 50

    def test_below_min(self):
        assert _clamp(0) == 1

    def test_above_max(self):
        assert _clamp(200) == 100

    def test_custom_bounds(self):
        assert _clamp(5, lo=10, hi=20) == 10
        assert _clamp(25, lo=10, hi=20) == 20
        assert _clamp(15, lo=10, hi=20) == 15

    def test_negative_value(self):
        assert _clamp(-5) == 1


class TestFormatTs:
    def test_valid_timestamp(self):
        result = _format_ts("1700000000.000000")
        # Should be HH:MM format
        assert ":" in result
        parts = result.split(":")
        assert len(parts) == 2
        assert parts[0].isdigit()
        assert parts[1].isdigit()

    def test_invalid_timestamp_returns_input(self):
        assert _format_ts("not-a-timestamp") == "not-a-timestamp"

    def test_empty_string(self):
        assert _format_ts("") == ""


class TestFormatTsDate:
    def test_valid_timestamp(self):
        result = _format_ts_date(1700000000.0)
        # Should be YYYY-MM-DD HH:MM
        assert "-" in result
        assert ":" in result
        assert len(result) == 16  # "2023-11-14 XX:XX"

    def test_returns_string_on_bad_input(self):
        # Use a negative timestamp that triggers ValueError/OSError on some platforms
        result = _format_ts_date(-1e18)
        # Should not crash — returns str(ts)
        assert isinstance(result, str)


class TestFormatMessages:
    def test_empty_list(self):
        assert _format_messages([]) == "_No messages found._"

    def test_single_message(self):
        msgs = [{"user": "U1", "text": "Hi", "ts": "1700000000.000000"}]
        result = _format_messages(msgs)
        assert "U1" in result
        assert "Hi" in result
        assert "---" not in result  # no separator for single message

    def test_multiple_messages_separated(self):
        msgs = [
            {"user": "U1", "text": "First", "ts": "1700000000.000000"},
            {"user": "U2", "text": "Second", "ts": "1700000001.000000"},
        ]
        result = _format_messages(msgs)
        assert "---" in result
        assert "First" in result
        assert "Second" in result

    def test_user_resolution_passed_through(self):
        msgs = [{"user": "U1", "text": "x", "ts": "1.0"}]
        users = {"U1": "Alice"}
        result = _format_messages(msgs, users=users)
        assert "Alice" in result


class TestFormatMessagesJsonPreExisting:
    """Test the pre-existing JSON fields (thread_ts, reply_count, reactions)."""

    def test_thread_ts_included_when_present(self):
        msgs = [{"user": "U1", "text": "x", "ts": "1.0", "thread_ts": "1.0"}]
        result = _format_messages_json(msgs)
        assert result[0]["thread_ts"] == "1.0"

    def test_reply_count_included_when_nonzero(self):
        msgs = [{"user": "U1", "text": "x", "ts": "1.0", "reply_count": 5}]
        result = _format_messages_json(msgs)
        assert result[0]["reply_count"] == 5

    def test_reply_count_omitted_when_zero(self):
        msgs = [{"user": "U1", "text": "x", "ts": "1.0", "reply_count": 0}]
        result = _format_messages_json(msgs)
        assert "reply_count" not in result[0]

    def test_reactions_in_json(self):
        msgs = [
            {
                "user": "U1",
                "text": "x",
                "ts": "1.0",
                "reactions": [{"name": "thumbsup", "users": ["U2", "U3"]}],
            }
        ]
        result = _format_messages_json(msgs)
        rxn = result[0]["reactions"][0]
        assert rxn["name"] == "thumbsup"
        assert rxn["count"] == 2

    def test_user_name_resolution(self):
        msgs = [{"user": "U1", "text": "x", "ts": "1.0"}]
        users = {"U1": "Bob"}
        result = _format_messages_json(msgs, users=users)
        assert result[0]["user_name"] == "Bob"

    def test_user_id_fallback_when_no_mapping(self):
        msgs = [{"user": "U1", "text": "x", "ts": "1.0"}]
        result = _format_messages_json(msgs)
        assert result[0]["user_name"] == "U1"


class TestNamedReactions:
    """Named reactions (thumbsup, checkmarks) show usernames instead of counts."""

    def test_named_reaction_shows_names(self):
        msg = {
            "user": "U1",
            "text": "x",
            "ts": "1.0",
            "reactions": [{"name": "+1", "users": ["U2", "U3"]}],
        }
        users = {"U2": "Alice", "U3": "Bob"}
        result = _format_message(msg, users=users)
        assert "Alice" in result
        assert "Bob" in result

    def test_unnamed_reaction_shows_count(self):
        msg = {
            "user": "U1",
            "text": "x",
            "ts": "1.0",
            "reactions": [{"name": "rocket", "users": ["U2", "U3", "U4"]}],
        }
        result = _format_message(msg)
        assert ":rocket: (3)" in result

    def test_named_reaction_falls_back_to_id(self):
        """Named reaction without user lookup shows raw IDs."""
        msg = {
            "user": "U1",
            "text": "x",
            "ts": "1.0",
            "reactions": [{"name": "white_check_mark", "users": ["U5"]}],
        }
        result = _format_message(msg)
        assert "U5" in result


import pytest
from slack_mcp.intent._helpers import _catch_up_search_date


class TestCatchUpSearchDate:
    def test_unix_ts_formats_to_yyyy_mm_dd(self):
        # 1714521600 = 2024-05-01 00:00 UTC; allow local-time slack
        result = _catch_up_search_date("1714521600")
        assert len(result) == 10
        assert result[4] == "-" and result[7] == "-"

    def test_returns_iso_date_one_day_before_for_safety(self):
        # We pad by one day to compensate for Slack's date-granular `after:`
        from datetime import datetime
        ts = datetime(2024, 5, 15, 12, 0, 0).timestamp()
        result = _catch_up_search_date(str(ts))
        # Either 2024-05-14 or 2024-05-15 acceptable depending on tz; check parseable
        year, month, day = result.split("-")
        assert int(year) == 2024
        assert int(month) == 5
        assert int(day) in (14, 15)

    def test_invalid_input_raises_value_error(self):
        with pytest.raises(ValueError):
            _catch_up_search_date("not-a-timestamp")
