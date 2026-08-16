"""Schema validation tests for the intent tools."""

import pytest
from pydantic import TypeAdapter, ValidationError

from slack_mcp.intent.schemas import (
    SlackFilesPayload,
    SlackReactPayload,
    SlackReadPayload,
    SlackWritePayload,
    SlackLookupPayload,
)


class TestSlackReactPayload:
    def setup_method(self):
        self.ta = TypeAdapter(SlackReactPayload)

    def test_add_valid(self):
        result = self.ta.validate_python({
            "action": "add",
            "channel": "C001",
            "timestamp": "1234567890.123",
            "name": "thumbsup",
        })
        assert result.action == "add"

    def test_remove_valid(self):
        result = self.ta.validate_python({
            "action": "remove",
            "channel": "C001",
            "timestamp": "1234567890.123",
            "name": "thumbsup",
        })
        assert result.action == "remove"

    def test_unknown_action_rejected(self):
        with pytest.raises(ValidationError) as e:
            self.ta.validate_python({
                "action": "toggle",
                "channel": "C001",
                "timestamp": "1234567890.123",
                "name": "thumbsup",
            })
        assert "expected tags" in str(e.value).lower()

    def test_empty_channel_rejected(self):
        with pytest.raises(ValidationError) as e:
            self.ta.validate_python({
                "action": "add",
                "channel": "",
                "timestamp": "1234567890.123",
                "name": "thumbsup",
            })
        assert "string_too_short" in str(e.value).lower() or "at least 1" in str(e.value).lower()

    def test_extra_field_rejected(self):
        with pytest.raises(ValidationError) as e:
            self.ta.validate_python({
                "action": "add",
                "channel": "C001",
                "timestamp": "1234567890.123",
                "name": "thumbsup",
                "extra_garbage": "nope",
            })
        assert "extra" in str(e.value).lower()


class TestSlackWritePayload:
    def setup_method(self):
        self.ta = TypeAdapter(SlackWritePayload)

    def test_send_minimal(self):
        result = self.ta.validate_python({
            "action": "send",
            "channel": "C001",
            "text": "hello",
        })
        assert result.action == "send"
        assert result.thread_ts is None

    def test_send_with_thread(self):
        result = self.ta.validate_python({
            "action": "send",
            "channel": "C001",
            "text": "reply",
            "thread_ts": "1234567890.123",
        })
        assert result.thread_ts == "1234567890.123"

    def test_update_requires_ts(self):
        with pytest.raises(ValidationError):
            self.ta.validate_python({
                "action": "update",
                "channel": "C001",
                "text": "edited",
            })

    def test_update_valid(self):
        result = self.ta.validate_python({
            "action": "update",
            "channel": "C001",
            "ts": "1234567890.123",
            "text": "edited",
        })
        assert result.ts == "1234567890.123"

    def test_mark_read_valid(self):
        result = self.ta.validate_python({
            "action": "mark_read",
            "channel": "C001",
            "ts": "1234567890.123",
        })
        assert result.action == "mark_read"

    def test_delete_requires_confirm_true(self):
        with pytest.raises(ValidationError):
            self.ta.validate_python({
                "action": "delete",
                "channel": "C001",
                "ts": "1234567890.123",
            })

        result = self.ta.validate_python({
            "action": "delete",
            "channel": "C001",
            "ts": "1234567890.123",
            "confirm": True,
        })
        assert result.action == "delete"

    def test_pin_and_unpin_valid(self):
        pin = self.ta.validate_python({
            "action": "pin",
            "channel": "C001",
            "ts": "1234567890.123",
        })
        unpin = self.ta.validate_python({
            "action": "unpin",
            "channel": "C001",
            "ts": "1234567890.123",
        })
        assert pin.action == "pin"
        assert unpin.action == "unpin"

    def test_send_with_ts_rejected(self):
        """Hybrid payload: send shouldn't accept ts."""
        with pytest.raises(ValidationError):
            self.ta.validate_python({
                "action": "send",
                "channel": "C001",
                "text": "hello",
                "ts": "1234567890.123",
            })

    def test_empty_text_rejected(self):
        with pytest.raises(ValidationError):
            self.ta.validate_python({
                "action": "send",
                "channel": "C001",
                "text": "",
            })


class TestSlackFilesPayload:
    def setup_method(self):
        self.ta = TypeAdapter(SlackFilesPayload)

    def test_list_with_url(self):
        result = self.ta.validate_python({
            "action": "list",
            "url": "https://leanix.slack.com/archives/C001/p1234567890123",
        })
        assert result.url is not None

    def test_list_with_channel_and_ts(self):
        result = self.ta.validate_python({
            "action": "list",
            "channel": "C001",
            "ts": "1234567890.123",
        })
        assert result.channel == "C001"
        assert result.ts == "1234567890.123"

    def test_list_with_neither_rejected(self):
        with pytest.raises(ValidationError) as e:
            self.ta.validate_python({"action": "list"})
        assert "url" in str(e.value).lower() or "channel" in str(e.value).lower()

    def test_list_with_both_rejected(self):
        with pytest.raises(ValidationError) as e:
            self.ta.validate_python({
                "action": "list",
                "url": "https://x",
                "channel": "C001",
                "ts": "1234567890.123",
            })
        assert "exactly one" in str(e.value).lower() or "both" in str(e.value).lower() or "either" in str(e.value).lower()

    def test_list_channel_without_ts_rejected(self):
        with pytest.raises(ValidationError):
            self.ta.validate_python({"action": "list", "channel": "C001"})

    def test_download_valid(self):
        result = self.ta.validate_python({
            "action": "download",
            "file_id": "F0B705DA3LJ",
        })
        assert result.file_id == "F0B705DA3LJ"

    def test_download_with_save_dir(self):
        result = self.ta.validate_python({
            "action": "download",
            "file_id": "F0B705DA3LJ",
            "save_dir": "/tmp",
        })
        assert result.save_dir == "/tmp"

    def test_get_by_id_valid(self):
        result = self.ta.validate_python({
            "action": "get_by_id",
            "file_id": "F0B705DA3LJ",
        })
        assert result.action == "get_by_id"

    def test_upload_valid(self):
        result = self.ta.validate_python({
            "action": "upload",
            "channel": "C001",
            "file_path": "/tmp/notes.md",
            "title": "Notes",
            "initial_comment": "Uploaded notes",
            "thread_ts": "1234567890.123",
        })
        assert result.action == "upload"
        assert result.title == "Notes"


class TestSlackReadPayload:
    def setup_method(self):
        self.ta = TypeAdapter(SlackReadPayload)

    def test_channel_minimal(self):
        result = self.ta.validate_python({"source": "channel", "channel": "C001"})
        assert result.limit == 20

    def test_channels_requires_nonempty_list(self):
        with pytest.raises(ValidationError):
            self.ta.validate_python({"source": "channels", "channels": []})

    def test_thread_requires_thread_ts(self):
        with pytest.raises(ValidationError):
            self.ta.validate_python({"source": "thread", "channel": "C001"})

    def test_link_requires_url(self):
        with pytest.raises(ValidationError):
            self.ta.validate_python({"source": "link"})

    def test_channel_rejects_thread_ts(self):
        """Hybrid payload: channel + thread_ts should fail."""
        with pytest.raises(ValidationError):
            self.ta.validate_python({
                "source": "channel", "channel": "C001", "thread_ts": "1.0",
            })

    def test_limit_bounds_enforced(self):
        with pytest.raises(ValidationError):
            self.ta.validate_python({"source": "channel", "channel": "C001", "limit": 200})


class TestSlackLookupPayload:
    def setup_method(self):
        self.ta = TypeAdapter(SlackLookupPayload)

    def test_user_valid(self):
        result = self.ta.validate_python({"type": "user", "query": "Jens"})
        assert result.query == "Jens"

    def test_users_with_limit(self):
        result = self.ta.validate_python({"type": "users", "query": "an", "limit": 25})
        assert result.limit == 25

    def test_channel_valid(self):
        result = self.ta.validate_python({"type": "channel", "query": "general"})
        assert result.query == "general"

    def test_channels_default_limit(self):
        result = self.ta.validate_python({"type": "channels", "query": "team"})
        assert result.limit == 10

    def test_empty_query_rejected(self):
        with pytest.raises(ValidationError):
            self.ta.validate_python({"type": "user", "query": ""})

    def test_unknown_type_rejected(self):
        with pytest.raises(ValidationError):
            self.ta.validate_python({"type": "group", "query": "x"})


from slack_mcp.intent.schemas import SlackCatchUpPayload


class TestSlackCatchUpPayload:
    def setup_method(self):
        self.ta = TypeAdapter(SlackCatchUpPayload)

    def test_minimal(self):
        result = self.ta.validate_python({"since": "1d"})
        assert result.since == "1d"
        assert result.limit_per_channel == 15
        assert result.max_total == 50
        assert result.aggregate_threads is False
        assert result.format == "markdown"

    def test_full(self):
        result = self.ta.validate_python({
            "since": "2w",
            "limit_per_channel": 100,
            "max_total": 500,
            "aggregate_threads": True,
            "format": "json",
        })
        assert result.since == "2w"
        assert result.aggregate_threads is True

    def test_empty_since_rejected(self):
        with pytest.raises(ValidationError):
            self.ta.validate_python({"since": ""})

    def test_extra_field_rejected(self):
        with pytest.raises(ValidationError):
            self.ta.validate_python({"since": "1d", "garbage": "nope"})

    def test_limit_bounds(self):
        with pytest.raises(ValidationError):
            self.ta.validate_python({"since": "1d", "limit_per_channel": 200})
        with pytest.raises(ValidationError):
            self.ta.validate_python({"since": "1d", "max_total": 1000})

    def test_until_optional_default_none(self):
        # Issue #18: `until` is optional. Omitting it = "through now".
        result = self.ta.validate_python({"since": "1d"})
        assert result.until is None

    def test_until_accepts_iso(self):
        result = self.ta.validate_python({
            "since": "2026-06-12T00:00:00Z",
            "until": "2026-06-13T00:00:00Z",
        })
        assert result.until == "2026-06-13T00:00:00Z"

    def test_empty_until_rejected(self):
        # Same min_length=1 rule as `since`.
        with pytest.raises(ValidationError):
            self.ta.validate_python({"since": "1d", "until": ""})


class TestSlackSectionsPayload:
    """Schema for slack_sections() — optional case-insensitive name filter.

    The whitespace-strip and casefold semantics happen in the impl, not
    in the schema. The schema only validates the field exists and is
    non-empty when given.
    """

    def test_empty_payload_valid(self):
        from slack_mcp.intent.schemas import SlackSectionsPayload

        payload = SlackSectionsPayload()
        assert payload.name_filter is None

    def test_name_filter_string_valid(self):
        from slack_mcp.intent.schemas import SlackSectionsPayload

        payload = SlackSectionsPayload(name_filter="Keep an eye")
        assert payload.name_filter == "Keep an eye"

    def test_name_filter_empty_string_rejected(self):
        from pydantic import ValidationError

        from slack_mcp.intent.schemas import SlackSectionsPayload

        with pytest.raises(ValidationError):
            SlackSectionsPayload(name_filter="")

    def test_extra_fields_rejected(self):
        from pydantic import ValidationError

        from slack_mcp.intent.schemas import SlackSectionsPayload

        with pytest.raises(ValidationError):
            SlackSectionsPayload(name_filter="x", random_field="y")
