"""Tests for pre-existing utility helpers in slack_mcp.intent._helpers.

Covers _clamp, _format_ts, _format_ts_date, _format_messages — functions
that existed before the forwarded-messages PR. Having these tests means
future changes won't silently regress existing behavior.
"""

import re
from datetime import datetime

from slack_mcp.intent._helpers import (
    _clamp,
    _format_message,
    _format_messages,
    _format_messages_json,
    _format_ts,
    _format_ts_date,
    _iso_ts,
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
    def test_valid_timestamp_is_labeled(self):
        result = _format_ts("1700000000.000000")
        # HH:MM followed by a non-empty tz label, e.g. "23:13 CET"
        assert re.fullmatch(r"\d{2}:\d{2} \S+", result), result

    def test_invalid_timestamp_returns_input(self):
        assert _format_ts("not-a-timestamp") == "not-a-timestamp"

    def test_empty_string(self):
        assert _format_ts("") == ""


class TestFormatTsDate:
    def test_valid_timestamp_is_labeled(self):
        result = _format_ts_date(1700000000.0)
        # YYYY-MM-DD HH:MM followed by a non-empty tz label
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2} \S+", result), result

    def test_returns_string_on_bad_input(self):
        # Use a negative timestamp that triggers ValueError/OSError on some platforms
        result = _format_ts_date(-1e18)
        # Should not crash — returns str(ts)
        assert isinstance(result, str)


class TestIsoTs:
    def test_returns_iso_with_explicit_offset(self):
        result = _iso_ts("1700000000.000000")
        # Round-trips as ISO-8601 and carries an explicit UTC offset
        assert datetime.fromisoformat(result).utcoffset() is not None

    def test_invalid_returns_empty(self):
        assert _iso_ts("not-a-timestamp") == ""

    def test_empty_returns_empty(self):
        assert _iso_ts("") == ""

    def test_none_returns_empty(self):
        # msg.get("ts") can be None if the source JSON has "ts": null
        assert _iso_ts(None) == ""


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


import time as _time
import pytest

from slack_mcp.intent._helpers import _parse_time_limit


class TestParseTimeLimit:
    """Test the time-shorthand parser used by every since/oldest/latest field.

    Regression: '1m' used to mean 1 month (~30 days). Users (and LLMs) read
    'm' as minutes by default, leading to wildly larger windows than
    intended. Fix: require explicit 'min' or 'mo'; reject bare 'm' with a
    clear error.
    """

    def test_none_passthrough(self):
        assert _parse_time_limit(None) is None

    def test_empty_string_passthrough(self):
        assert _parse_time_limit("") == ""

    def test_unix_timestamp_passthrough(self):
        # Raw timestamps not matching the regex pass through unchanged
        assert _parse_time_limit("1700000000") == "1700000000"
        assert _parse_time_limit("1700000000.123456") == "1700000000.123456"

    def test_hours_unchanged(self):
        result = _parse_time_limit("3h")
        # Should be ~now - 3*3600
        assert float(result) == pytest.approx(_time.time() - 3 * 3600, abs=2)

    def test_days_unchanged(self):
        result = _parse_time_limit("2d")
        assert float(result) == pytest.approx(_time.time() - 2 * 86400, abs=2)

    def test_weeks_unchanged(self):
        result = _parse_time_limit("1w")
        assert float(result) == pytest.approx(_time.time() - 604800, abs=2)

    def test_minutes_explicit(self):
        result = _parse_time_limit("5min")
        assert float(result) == pytest.approx(_time.time() - 5 * 60, abs=2)

    def test_minutes_single(self):
        result = _parse_time_limit("1min")
        assert float(result) == pytest.approx(_time.time() - 60, abs=2)

    def test_months_explicit(self):
        result = _parse_time_limit("2mo")
        # 30 days per month
        assert float(result) == pytest.approx(_time.time() - 2 * 30 * 86400, abs=2)

    def test_bare_m_rejected_as_ambiguous(self):
        """'1m' must NOT silently mean months. Reject with a clear error."""
        with pytest.raises(ValueError) as e:
            _parse_time_limit("1m")
        msg = str(e.value).lower()
        assert "ambiguous" in msg or "min" in msg or "mo" in msg

    def test_bare_10m_rejected(self):
        with pytest.raises(ValueError):
            _parse_time_limit("10m")

    def test_unknown_unit_passes_through(self):
        # Other strings (not matching the regex) pass through unchanged —
        # this is how Unix timestamps survive
        assert _parse_time_limit("abc") == "abc"


class TestParseTimeLimitISO8601:
    """Issue #15: ISO 8601 was silently passed to Slack's API, which
    doesn't recognise the shape, so calls returned 0 messages with no
    error signal. Now we parse to Unix seconds with explicit UTC for
    naive datetimes (host-local would drift across deploy environments).
    """

    def test_iso_with_z_utc(self):
        # 2026-06-12T00:00:00Z = 1781222400
        assert _parse_time_limit("2026-06-12T00:00:00Z") == str(1781222400.0)

    def test_iso_with_lowercase_z(self):
        # Slack's own UI sometimes copies lowercase 'z'. Treat the same.
        assert _parse_time_limit("2026-06-12T00:00:00z") == str(1781222400.0)

    def test_iso_with_offset(self):
        # 2026-06-12T02:00:00+02:00 = same instant as 00:00:00Z
        assert _parse_time_limit("2026-06-12T02:00:00+02:00") == str(1781222400.0)

    def test_iso_naive_treated_as_utc(self, monkeypatch):
        """Naive datetime ⇒ UTC, never host-local TZ.

        This test deliberately monkeypatches TZ to a non-UTC zone so a
        regression to ``.timestamp()`` on naive (which uses local TZ)
        would produce a wrong epoch and fail.
        """
        import time as _t
        monkeypatch.setenv("TZ", "America/Los_Angeles")
        if hasattr(_t, "tzset"):
            _t.tzset()
        try:
            assert _parse_time_limit("2026-06-12T00:00:00") == str(1781222400.0)
        finally:
            monkeypatch.delenv("TZ", raising=False)
            if hasattr(_t, "tzset"):
                _t.tzset()

    def test_date_only_treated_as_utc_midnight(self, monkeypatch):
        import time as _t
        monkeypatch.setenv("TZ", "America/Los_Angeles")
        if hasattr(_t, "tzset"):
            _t.tzset()
        try:
            assert _parse_time_limit("2026-06-12") == str(1781222400.0)
        finally:
            monkeypatch.delenv("TZ", raising=False)
            if hasattr(_t, "tzset"):
                _t.tzset()

    def test_malformed_iso_raises(self):
        # Silent pass-through is exactly the bug #15 was filed for.
        with pytest.raises(ValueError) as e:
            _parse_time_limit("2026-13-99T00:00:00Z")
        assert "ISO 8601" in str(e.value)

    def test_unix_timestamp_still_passes_through(self):
        # The ISO branch is anchored on YYYY-MM-DD, so existing Unix-ts
        # behaviour is unchanged.
        assert _parse_time_limit("1700000000") == "1700000000"
        assert _parse_time_limit("1700000000.123456") == "1700000000.123456"


class TestParseRetryAfter:
    """Issue #9: Retry-After can be either integer-seconds or HTTP-date."""

    def test_none_returns_none(self):
        from slack_mcp.intent._helpers import _parse_retry_after
        assert _parse_retry_after(None) is None
        assert _parse_retry_after("") is None

    def test_integer_seconds(self):
        from slack_mcp.intent._helpers import _parse_retry_after
        assert _parse_retry_after("30") == 30
        assert _parse_retry_after("  30  ") == 30

    def test_http_date(self):
        # Pick a date well in the future so the result is positive
        from slack_mcp.intent._helpers import _parse_retry_after
        result = _parse_retry_after("Wed, 21 Oct 2099 07:28:00 GMT")
        assert result is not None and result > 0

    def test_garbage_returns_none(self):
        from slack_mcp.intent._helpers import _parse_retry_after
        assert _parse_retry_after("not-a-date") is None
