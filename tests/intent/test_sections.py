"""Dispatcher tests for slack_sections (issue #26).

Two-endpoint fusion: `users.channelSections.list` + `stars.list`.
Per spec, `stars.list` is only called if the `stars`-typed placeholder
is present in `channelSections.list` — respects the user's choice to
remove Starred from their sidebar.

All tests mock `_slack_call` and drive off captured-real fixtures in
``tests/intent/fixtures/``.
"""

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

FIXTURE_DIR = Path(__file__).parent / "fixtures"


def _load_fixture(name: str) -> dict:
    """Load a JSON fixture from tests/intent/fixtures/."""
    return json.loads((FIXTURE_DIR / name).read_text())


def _parse(raw: str) -> dict:
    """Strip the [BEGIN/END UNTRUSTED] wrapper and parse the JSON body."""
    return json.loads(
        raw.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n")[1]
        .split("\n[END UNTRUSTED CONTENT")[0]
    )


def test_fixtures_load():
    """Sanity check: every fixture file used by the rest of the suite parses."""
    for name in (
        "users_channel_sections.json",
        "users_channel_sections_no_stars.json",
        "users_channel_sections_paginated_p1.json",
        "users_channel_sections_paginated_p2.json",
        "stars_list.json",
        "stars_list_paginated_p1.json",
        "stars_list_paginated_p2.json",
    ):
        data = _load_fixture(name)
        assert data.get("ok") is True


class TestSlackSectionsHappyPath:
    """Full-fixture happy path: Keep an eye + synthetic Starred surface,
    6 built-ins filtered to meta.dropped, channel_type derived correctly,
    disambiguation_required true only for G-prefix members.
    """

    async def test_full_response_shape(self, mock_ctx):
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        sections_fx = _load_fixture("users_channel_sections.json")
        stars_fx = _load_fixture("stars_list.json")

        async def fake_call(_auth, _config, method, **_kwargs):
            if method == "users.channelSections.list":
                return sections_fx
            if method == "stars.list":
                return stars_fx
            raise AssertionError(f"unexpected method: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            raw = await _slack_sections_impl(mock_ctx, SlackSectionsPayload())

        data = _parse(raw)
        assert data["type"] == "sections"

        # Two sections: synthetic Starred + Keep an eye. Built-ins filtered.
        names = [s["name"] for s in data["sections"]]
        assert "Starred" in names
        assert "Keep an eye" in names
        assert len(data["sections"]) == 2

        # Section order: Starred (placeholder was index 2) before Keep an eye (index 3).
        assert names == ["Starred", "Keep an eye"]

        # Starred section structure
        starred = next(s for s in data["sections"] if s["name"] == "Starred")
        assert starred["id"] == "L000000003"
        assert starred["section_type"] == "stars"
        assert len(starred["members"]) == 5
        # stars.list authoritative type field maps group→mpim
        starred_types = [m["channel_type"] for m in starred["members"]]
        assert starred_types == ["channel", "im", "channel", "mpim", "im"]
        # disambiguation_required true only for the G-prefix member
        starred_disamb = [m["disambiguation_required"] for m in starred["members"]]
        assert starred_disamb == [False, False, False, True, False]

        # Keep an eye structure
        keep = next(s for s in data["sections"] if s["name"] == "Keep an eye")
        assert keep["id"] == "L000000004"
        assert keep["section_type"] == "standard"
        assert len(keep["members"]) == 5
        # prefix-mapping in this path
        keep_types = [m["channel_type"] for m in keep["members"]]
        assert keep_types == ["channel", "im", "channel", "im", "mpim"]
        keep_disamb = [m["disambiguation_required"] for m in keep["members"]]
        assert keep_disamb == [False, False, False, False, True]

        # meta.dropped: 6 built-in types, 0 non-conversation stars
        dropped_kinds = {d["kind"] for d in data["meta"]["dropped"]}
        for builtin in (
            "builtin_section:salesforce_records",
            "builtin_section:slack_connect",
            "builtin_section:channels",
            "builtin_section:direct_messages",
            "builtin_section:recent_apps",
            "builtin_section:agents",
        ):
            assert builtin in dropped_kinds
        non_conv = next(
            d for d in data["meta"]["dropped"]
            if d["kind"] == "non_conversation_stars"
        )
        assert non_conv["count"] == 0


class TestSlackSectionsRegistration:
    """register_reads() exposes slack_sections as a tool."""

    async def test_slack_sections_registered(self):
        from fastmcp import FastMCP

        from slack_mcp.intent.reads import register_reads

        mcp = FastMCP("test")
        register_reads(mcp)

        # List registered tool names — slack_sections must appear.
        tool_names = [t.name for t in await mcp.list_tools()]
        assert "slack_sections" in tool_names


class TestSlackSectionsNameFilter:
    """name_filter: case-insensitive full-string match, whitespace
    stripped from both filter and section names before comparison.
    """

    @staticmethod
    def _fake_call(sections_fx, stars_fx):
        async def fake(_auth, _config, method, **_kwargs):
            if method == "users.channelSections.list":
                return sections_fx
            if method == "stars.list":
                return stars_fx
            raise AssertionError(f"unexpected: {method}")
        return fake

    async def test_case_insensitive_match(self, mock_ctx):
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        sections_fx = _load_fixture("users_channel_sections.json")
        stars_fx = _load_fixture("stars_list.json")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=self._fake_call(sections_fx, stars_fx),
        ):
            raw = await _slack_sections_impl(
                mock_ctx, SlackSectionsPayload(name_filter="keep an eye"),
            )

        data = _parse(raw)
        assert [s["name"] for s in data["sections"]] == ["Keep an eye"]

    async def test_whitespace_tolerance(self, mock_ctx):
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        # Section name in fixture is "Keep an eye". Filter has padding.
        sections_fx = _load_fixture("users_channel_sections.json")
        stars_fx = _load_fixture("stars_list.json")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=self._fake_call(sections_fx, stars_fx),
        ):
            raw = await _slack_sections_impl(
                mock_ctx, SlackSectionsPayload(name_filter="  Keep an eye  "),
            )

        data = _parse(raw)
        assert [s["name"] for s in data["sections"]] == ["Keep an eye"]

    async def test_no_match_returns_empty(self, mock_ctx):
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        sections_fx = _load_fixture("users_channel_sections.json")
        stars_fx = _load_fixture("stars_list.json")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=self._fake_call(sections_fx, stars_fx),
        ):
            raw = await _slack_sections_impl(
                mock_ctx, SlackSectionsPayload(name_filter="Nonexistent"),
            )

        data = _parse(raw)
        assert data["sections"] == []


class TestSlackSectionsNameSynthesis:
    """Empty `name` on type=stars → synthesise 'Starred'. Non-empty name
    preserved (handles localisation, future user-customised names).
    """

    async def test_empty_stars_name_synthesised(self, mock_ctx):
        # Default fixture has name="" on the stars placeholder.
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        sections_fx = _load_fixture("users_channel_sections.json")
        stars_fx = _load_fixture("stars_list.json")

        async def fake_call(_auth, _config, method, **_kwargs):
            if method == "users.channelSections.list":
                return sections_fx
            if method == "stars.list":
                return stars_fx
            raise AssertionError(f"unexpected: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            raw = await _slack_sections_impl(mock_ctx, SlackSectionsPayload())

        data = _parse(raw)
        starred = next(s for s in data["sections"] if s["section_type"] == "stars")
        assert starred["name"] == "Starred"

    async def test_slack_provided_stars_name_preserved(self, mock_ctx):
        """If Slack returns a non-empty name on the stars section (e.g.
        a localised label or user customisation), don't overwrite it.
        """
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        # Custom fixture variant: same as users_channel_sections.json but
        # the stars section name is "Mit Stern". Build it inline.
        sections_fx = _load_fixture("users_channel_sections.json")
        # Mutate (this is a per-test copy: json.loads always returns a new dict)
        for s in sections_fx["channel_sections"]:
            if s["type"] == "stars":
                s["name"] = "Mit Stern"
        stars_fx = _load_fixture("stars_list.json")

        async def fake_call(_auth, _config, method, **_kwargs):
            if method == "users.channelSections.list":
                return sections_fx
            if method == "stars.list":
                return stars_fx
            raise AssertionError(f"unexpected: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            raw = await _slack_sections_impl(mock_ctx, SlackSectionsPayload())

        data = _parse(raw)
        starred = next(s for s in data["sections"] if s["section_type"] == "stars")
        assert starred["name"] == "Mit Stern"


class TestSlackSectionsStarsAbsent:
    """When the user removes Starred from their sidebar, the `stars`
    placeholder is absent from users.channelSections.list. The impl
    must NOT call stars.list and must NOT synthesise a Starred section.
    """

    async def test_no_stars_placeholder_skips_stars_call_and_section(
        self, mock_ctx,
    ):
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        sections_fx = _load_fixture("users_channel_sections_no_stars.json")
        # Track methods called by the mock.
        called_methods: list[str] = []

        async def fake_call(_auth, _config, method, **_kwargs):
            called_methods.append(method)
            if method == "users.channelSections.list":
                return sections_fx
            raise AssertionError(
                f"stars.list (or other endpoint) called when stars placeholder absent: {method}"
            )

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            raw = await _slack_sections_impl(mock_ctx, SlackSectionsPayload())

        data = _parse(raw)
        # stars.list must NOT have been called.
        assert "stars.list" not in called_methods
        # No Starred section in output.
        names = [s["name"] for s in data["sections"]]
        assert "Starred" not in names
        assert names == ["Keep an eye"]
        # Regression guard for Tasks 4+5 fix: stars.list was never called,
        # so the non_conversation_stars entry must NOT appear in meta.dropped.
        # The guard at _slack_sections_impl gates this on stars_section_present;
        # this assertion catches a regression that removes that guard.
        dropped_kinds = {d["kind"] for d in data["meta"]["dropped"]}
        assert "non_conversation_stars" not in dropped_kinds


class TestSlackSectionsPagination:
    """Both users.channelSections.list and stars.list paginate. The impl
    loops on next_cursor until exhausted; the spec dismissed pagination
    in v1, Gemini cross-model review caught it. Test both endpoints.
    """

    async def test_channel_sections_paginated(self, mock_ctx):
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        page1 = _load_fixture("users_channel_sections_paginated_p1.json")
        page2 = _load_fixture("users_channel_sections_paginated_p2.json")
        empty_stars = {"ok": True, "items": []}

        call_counts: dict[str, int] = {}

        async def fake_call(_auth, _config, method, **kwargs):
            call_counts[method] = call_counts.get(method, 0) + 1
            if method == "users.channelSections.list":
                if "cursor" in kwargs:
                    assert kwargs["cursor"] == "PAGE2CURSOR"
                    return page2
                return page1
            if method == "stars.list":
                return empty_stars
            raise AssertionError(f"unexpected: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            raw = await _slack_sections_impl(mock_ctx, SlackSectionsPayload())

        data = _parse(raw)
        # Both pages' standard sections present
        names = [s["name"] for s in data["sections"]]
        assert "Keep an eye" in names
        assert "Customer threads" in names
        # users.channelSections.list called twice (page 1 + page 2)
        assert call_counts["users.channelSections.list"] == 2
        # No stars placeholder in either page → stars.list not called
        assert call_counts.get("stars.list", 0) == 0

    async def test_stars_paginated(self, mock_ctx):
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        # Sections fixture with a stars placeholder.
        sections_fx = _load_fixture("users_channel_sections.json")
        page1 = _load_fixture("stars_list_paginated_p1.json")
        page2 = _load_fixture("stars_list_paginated_p2.json")

        stars_call_count = 0

        async def fake_call(_auth, _config, method, **kwargs):
            nonlocal stars_call_count
            if method == "users.channelSections.list":
                return sections_fx
            if method == "stars.list":
                stars_call_count += 1
                if "cursor" in kwargs:
                    assert kwargs["cursor"] == "STARSPAGE2"
                    return page2
                return page1
            raise AssertionError(f"unexpected: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            raw = await _slack_sections_impl(mock_ctx, SlackSectionsPayload())

        data = _parse(raw)
        starred = next(s for s in data["sections"] if s["section_type"] == "stars")
        # Both pages' items merged: 1 from p1 + 1 from p2.
        assert len(starred["members"]) == 2
        assert stars_call_count == 2

    async def test_stars_placeholder_but_empty_items_omits_starred(
        self, mock_ctx,
    ):
        """Placeholder is present but stars.list returns empty items.
        The Starred section is omitted entirely — no empty wrapper.
        """
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        sections_fx = _load_fixture("users_channel_sections.json")
        empty_stars = {"ok": True, "items": []}

        async def fake_call(_auth, _config, method, **_kwargs):
            if method == "users.channelSections.list":
                return sections_fx
            if method == "stars.list":
                return empty_stars
            raise AssertionError(f"unexpected: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            raw = await _slack_sections_impl(mock_ctx, SlackSectionsPayload())

        data = _parse(raw)
        names = [s["name"] for s in data["sections"]]
        assert "Starred" not in names

    async def test_non_advancing_cursor_terminates_channel_sections(
        self, mock_ctx,
    ):
        """Slack's ``users.channelSections.list`` returns a non-advancing
        cursor on single-page workspaces — the same cursor token is
        repeated on every call. Without explicit detection the loop
        runs to _SECTIONS_MAX_PAGES and accumulates duplicate sections.

        Live verification on 2026-06-26 produced ~50 duplicate "Keep an
        eye" sections and 50 builtin-section drop entries because of
        this. The fix: treat ``next_cursor == cursor`` as end-of-list.
        """
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        # Single-page sections fixture, but its cursor is non-empty AND
        # never advances (mirrors production Slack behaviour).
        sections_fx = _load_fixture("users_channel_sections.json")
        sections_fx_with_cursor = dict(sections_fx)
        sections_fx_with_cursor["cursor"] = "L_NEVER_ADVANCES"

        call_count = 0

        async def fake_call(_auth, _config, method, **_kwargs):
            nonlocal call_count
            if method == "users.channelSections.list":
                call_count += 1
                # Return the same payload (same cursor) every call.
                return sections_fx_with_cursor
            if method == "stars.list":
                return {"ok": True, "items": []}
            raise AssertionError(f"unexpected: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            raw = await _slack_sections_impl(mock_ctx, SlackSectionsPayload())

        data = _parse(raw)
        # Loop terminated after 2 calls: first fetch + one repeat that
        # detected the non-advancing cursor and broke.
        assert call_count == 2
        # No duplicates — only one Keep an eye section.
        keep_count = sum(
            1 for s in data["sections"] if s["name"] == "Keep an eye"
        )
        assert keep_count == 1
        # Builtin drop counts reflect a single fetch, not 50.
        for d in data["meta"]["dropped"]:
            if d["kind"].startswith("builtin_section:"):
                assert d["count"] == 1, (
                    f"{d['kind']} count={d['count']} — non-advancing-"
                    "cursor loop ran more than twice"
                )

    async def test_non_advancing_cursor_terminates_stars(self, mock_ctx):
        """Same defensive pattern for ``stars.list``: a non-advancing
        ``next_cursor`` must terminate the loop instead of looping to
        the runaway-guard ceiling.
        """
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        sections_fx = _load_fixture("users_channel_sections.json")
        # stars.list returns the same payload with a non-advancing cursor.
        stars_fx = {
            "ok": True,
            "items": [
                {"type": "channel", "channel": "C000000010", "date_create": 1},
            ],
            "response_metadata": {"next_cursor": "STARS_NEVER_ADVANCES"},
        }

        stars_call_count = 0

        async def fake_call(_auth, _config, method, **_kwargs):
            nonlocal stars_call_count
            if method == "users.channelSections.list":
                return sections_fx
            if method == "stars.list":
                stars_call_count += 1
                return stars_fx
            raise AssertionError(f"unexpected: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            raw = await _slack_sections_impl(mock_ctx, SlackSectionsPayload())

        data = _parse(raw)
        # Two calls: first fetch + one repeat detecting non-advance.
        assert stars_call_count == 2
        starred = next(s for s in data["sections"] if s["section_type"] == "stars")
        # Only 1 member — the second call's duplicate page is discarded
        # because the server returned a cursor we'd already requested.
        assert len(starred["members"]) == 1


class TestSlackSectionsMetaDropped:
    """meta.dropped tracks: non-conversation stars (messages/files),
    malformed star items, duplicate stars sections, unknown section
    types, unknown member ID prefixes, and built-in section types.
    These never raise — only schema-drift raises.
    """

    async def test_non_conversation_stars_dropped(self, mock_ctx):
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        sections_fx = _load_fixture("users_channel_sections.json")
        # Inject non-conversation stars (message + file) alongside real ones.
        stars_fx = {
            "ok": True,
            "items": [
                {"type": "channel", "channel": "C000000010", "date_create": 1},
                {"type": "message", "channel": "C000000099", "message": {"ts": "1.2"}},
                {"type": "file", "file": "F000000099"},
            ],
        }

        async def fake_call(_auth, _config, method, **_kwargs):
            if method == "users.channelSections.list":
                return sections_fx
            if method == "stars.list":
                return stars_fx
            raise AssertionError(f"unexpected: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            raw = await _slack_sections_impl(mock_ctx, SlackSectionsPayload())

        data = _parse(raw)
        non_conv = next(
            d for d in data["meta"]["dropped"]
            if d["kind"] == "non_conversation_stars"
        )
        assert non_conv["count"] == 2

    async def test_malformed_star_items_dropped(self, mock_ctx):
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        sections_fx = _load_fixture("users_channel_sections.json")
        # Two malformed: missing type, missing channel for a recognised type.
        stars_fx = {
            "ok": True,
            "items": [
                {"channel": "C000000099"},  # missing type
                {"type": "channel"},          # missing channel field
                {"type": "im", "channel": "D000000010"},
            ],
        }

        async def fake_call(_auth, _config, method, **_kwargs):
            if method == "users.channelSections.list":
                return sections_fx
            if method == "stars.list":
                return stars_fx
            raise AssertionError(f"unexpected: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            raw = await _slack_sections_impl(mock_ctx, SlackSectionsPayload())

        data = _parse(raw)
        malformed = next(
            d for d in data["meta"]["dropped"]
            if d["kind"] == "malformed_star_item"
        )
        assert malformed["count"] == 2

    async def test_duplicate_stars_section_counted(self, mock_ctx):
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        # Two stars-typed sections (Slack bug case). First wins; second counted.
        sections_fx = {
            "ok": True,
            "channel_sections": [
                {
                    "channel_section_id": "L000000003",
                    "name": "",
                    "type": "stars",
                    "last_updated": 1,
                    "channel_ids_page": {"channel_ids": [], "count": 0},
                    "is_redacted": False,
                },
                {
                    "channel_section_id": "L000000099",
                    "name": "",
                    "type": "stars",
                    "last_updated": 1,
                    "channel_ids_page": {"channel_ids": [], "count": 0},
                    "is_redacted": False,
                },
            ],
            "count": 2,
            "cursor": "",
        }
        stars_fx = {
            "ok": True,
            "items": [{"type": "channel", "channel": "C000000020", "date_create": 1}],
        }

        async def fake_call(_auth, _config, method, **_kwargs):
            if method == "users.channelSections.list":
                return sections_fx
            if method == "stars.list":
                return stars_fx
            raise AssertionError(f"unexpected: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            raw = await _slack_sections_impl(mock_ctx, SlackSectionsPayload())

        data = _parse(raw)
        dup = next(
            d for d in data["meta"]["dropped"]
            if d["kind"] == "duplicate_stars_section"
        )
        assert dup["count"] == 1
        # Only ONE Starred section in output.
        assert sum(1 for s in data["sections"] if s["section_type"] == "stars") == 1

    async def test_unknown_section_type_dropped_not_raised(self, mock_ctx):
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        sections_fx = {
            "ok": True,
            "channel_sections": [
                {
                    "channel_section_id": "L000000004",
                    "name": "Keep an eye",
                    "type": "standard",
                    "last_updated": 1,
                    "channel_ids_page": {"channel_ids": ["C000000001"], "count": 1},
                    "is_redacted": False,
                },
                {
                    "channel_section_id": "L000000050",
                    "name": "Future Slack Thing",
                    "type": "future_slack_innovation",
                    "last_updated": 1,
                    "channel_ids_page": {"channel_ids": [], "count": 0},
                    "is_redacted": False,
                },
            ],
            "count": 2,
            "cursor": "",
        }

        async def fake_call(_auth, _config, method, **_kwargs):
            if method == "users.channelSections.list":
                return sections_fx
            raise AssertionError(f"unexpected: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            raw = await _slack_sections_impl(mock_ctx, SlackSectionsPayload())

        data = _parse(raw)
        unk = next(
            d for d in data["meta"]["dropped"]
            if d["kind"] == "unknown_section_type:future_slack_innovation"
        )
        assert unk["count"] == 1
        # No Starred / unknown section in output — only "Keep an eye".
        assert [s["name"] for s in data["sections"]] == ["Keep an eye"]

    async def test_unknown_id_prefix_dropped(self, mock_ctx):
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        sections_fx = {
            "ok": True,
            "channel_sections": [
                {
                    "channel_section_id": "L000000004",
                    "name": "Keep an eye",
                    "type": "standard",
                    "last_updated": 1,
                    "channel_ids_page": {
                        "channel_ids": ["C000000001", "X000000099"],
                        "count": 2,
                    },
                    "is_redacted": False,
                },
            ],
            "count": 1,
            "cursor": "",
        }

        async def fake_call(_auth, _config, method, **_kwargs):
            if method == "users.channelSections.list":
                return sections_fx
            raise AssertionError(f"unexpected: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            raw = await _slack_sections_impl(mock_ctx, SlackSectionsPayload())

        data = _parse(raw)
        keep = next(s for s in data["sections"] if s["name"] == "Keep an eye")
        # X-prefix dropped; only C member remains.
        assert [m["id"] for m in keep["members"]] == ["C000000001"]
        unk = next(
            d for d in data["meta"]["dropped"]
            if d["kind"] == "unknown_id_prefix:X"
        )
        assert unk["count"] == 1


class TestSlackSectionsSchemaDrift:
    """Schema-drift fails loudly. Three categories: missing top-level
    keys, missing required per-section fields, missing stars.list items.
    """

    async def test_missing_channel_sections_key_raises(self, mock_ctx):
        from fastmcp.exceptions import ToolError

        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        async def fake_call(_auth, _config, method, **_kwargs):
            if method == "users.channelSections.list":
                return {"ok": True}  # missing channel_sections
            raise AssertionError(f"unexpected: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            with pytest.raises(ToolError, match="missing `channel_sections`"):
                await _slack_sections_impl(mock_ctx, SlackSectionsPayload())

    async def test_missing_section_required_fields_raises(self, mock_ctx):
        from fastmcp.exceptions import ToolError

        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        sections_fx = {
            "ok": True,
            "channel_sections": [
                {"name": "Broken", "last_updated": 1},  # missing id + type
            ],
            "count": 1, "cursor": "",
        }

        async def fake_call(_auth, _config, method, **_kwargs):
            if method == "users.channelSections.list":
                return sections_fx
            raise AssertionError(f"unexpected: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            with pytest.raises(ToolError, match="missing required field"):
                await _slack_sections_impl(mock_ctx, SlackSectionsPayload())

    async def test_missing_stars_items_key_raises(self, mock_ctx):
        from fastmcp.exceptions import ToolError

        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        sections_fx = _load_fixture("users_channel_sections.json")

        async def fake_call(_auth, _config, method, **_kwargs):
            if method == "users.channelSections.list":
                return sections_fx
            if method == "stars.list":
                return {"ok": True}  # missing items
            raise AssertionError(f"unexpected: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            with pytest.raises(ToolError, match="missing `items`"):
                await _slack_sections_impl(mock_ctx, SlackSectionsPayload())


class TestSlackSectionsEndpointFailure:
    """Strict mode: either endpoint failure propagates as-is (SlackAPIError
    for upstream API errors; ToolError for schema-drift handled elsewhere).
    No partial responses returned.
    """

    async def test_channel_sections_endpoint_failure_propagates(self, mock_ctx):
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload
        from slack_mcp.slack_client import SlackAPIError

        async def fake_call(_auth, _config, method, **_kwargs):
            if method == "users.channelSections.list":
                raise SlackAPIError("ratelimited", method)
            raise AssertionError(f"unexpected: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            with pytest.raises(SlackAPIError):
                await _slack_sections_impl(mock_ctx, SlackSectionsPayload())

    async def test_stars_endpoint_failure_propagates(self, mock_ctx):
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload
        from slack_mcp.slack_client import SlackAPIError

        sections_fx = _load_fixture("users_channel_sections.json")

        async def fake_call(_auth, _config, method, **_kwargs):
            if method == "users.channelSections.list":
                return sections_fx
            if method == "stars.list":
                raise SlackAPIError("ratelimited", method)
            raise AssertionError(f"unexpected: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            with pytest.raises(SlackAPIError):
                await _slack_sections_impl(mock_ctx, SlackSectionsPayload())


class TestSlackSectionsDuplicateIdentity:
    """Duplicates across sections are preserved (a member can legitimately
    be in both Keep an eye and Starred). Duplicate section names are also
    preserved — distinguished by `id`.
    """

    async def test_member_in_both_starred_and_custom(self, mock_ctx):
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        # C000000001 is in both Keep an eye AND starred.
        sections_fx = _load_fixture("users_channel_sections.json")
        stars_fx = {
            "ok": True,
            "items": [
                {"type": "channel", "channel": "C000000001", "date_create": 1},
            ],
        }

        async def fake_call(_auth, _config, method, **_kwargs):
            if method == "users.channelSections.list":
                return sections_fx
            if method == "stars.list":
                return stars_fx
            raise AssertionError(f"unexpected: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            raw = await _slack_sections_impl(mock_ctx, SlackSectionsPayload())

        data = _parse(raw)
        starred = next(s for s in data["sections"] if s["section_type"] == "stars")
        keep = next(s for s in data["sections"] if s["name"] == "Keep an eye")
        assert "C000000001" in [m["id"] for m in starred["members"]]
        assert "C000000001" in [m["id"] for m in keep["members"]]

    async def test_two_standard_sections_with_same_name_kept_separate(
        self, mock_ctx,
    ):
        from slack_mcp.intent.reads import _slack_sections_impl
        from slack_mcp.intent.schemas import SlackSectionsPayload

        sections_fx = {
            "ok": True,
            "channel_sections": [
                {
                    "channel_section_id": "L000000010",
                    "name": "Follow up",
                    "type": "standard",
                    "last_updated": 1,
                    "channel_ids_page": {"channel_ids": ["C000000010"], "count": 1},
                    "is_redacted": False,
                },
                {
                    "channel_section_id": "L000000011",
                    "name": "Follow up",
                    "type": "standard",
                    "last_updated": 1,
                    "channel_ids_page": {"channel_ids": ["C000000011"], "count": 1},
                    "is_redacted": False,
                },
            ],
            "count": 2, "cursor": "",
        }

        async def fake_call(_auth, _config, method, **_kwargs):
            if method == "users.channelSections.list":
                return sections_fx
            raise AssertionError(f"unexpected: {method}")

        with patch(
            "slack_mcp.intent.reads._slack_call",
            new_callable=AsyncMock,
            side_effect=fake_call,
        ):
            raw = await _slack_sections_impl(mock_ctx, SlackSectionsPayload())

        data = _parse(raw)
        followups = [s for s in data["sections"] if s["name"] == "Follow up"]
        assert len(followups) == 2
        ids = {s["id"] for s in followups}
        assert ids == {"L000000010", "L000000011"}
