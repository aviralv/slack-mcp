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
        # Non-429 errors keep the existing "drop the candidate" behaviour;
        # only rate-limited surfaces in unresolved_mentions. Distinguishing
        # them at the type level lets the loop branch cleanly.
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

