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
