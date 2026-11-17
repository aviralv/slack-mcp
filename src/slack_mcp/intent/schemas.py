"""Pydantic discriminated-union schemas for the slack-mcp intent tools.

Every variant uses ``model_config = ConfigDict(extra="forbid")`` so hybrid
payloads fail loudly with per-field errors. Required string and list fields
use ``min_length=1`` to prevent empty payloads from reaching downstream APIs.

Discriminator fields:
- ``action`` for mutation tools (slack_write, slack_react, slack_files)
- ``source`` for cross-shape reads (slack_read)
- ``type`` for cross-shape lookups (slack_lookup)
"""

from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Shared time-argument format, used by every time-floor/ceiling field below.
# Full semantics (fixture replay, monotonicity, channel-pool behaviour) live in the README.
_TIME_FMT = "Unix ts, shorthand (5min/3h/1d/2w/1mo), or ISO 8601; naive = UTC"


# ============================================================
# slack_react (action=add | remove)
# ============================================================


class ReactAdd(BaseModel):
    """Add an emoji reaction to a message."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["add"]
    channel: Annotated[str, Field(min_length=1, description="Channel ID where the message lives")]
    timestamp: Annotated[str, Field(min_length=1, description="Timestamp of the message to react to")]
    name: Annotated[str, Field(min_length=1, description="Emoji name without colons (e.g. 'thumbsup')")]


class ReactRemove(BaseModel):
    """Remove an emoji reaction from a message."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["remove"]
    channel: Annotated[str, Field(min_length=1, description="Channel ID")]
    timestamp: Annotated[str, Field(min_length=1, description="Timestamp of the message")]
    name: Annotated[str, Field(min_length=1, description="Emoji name without colons")]


SlackReactPayload = Annotated[
    Union[ReactAdd, ReactRemove],
    Field(discriminator="action"),
]


# ============================================================
# slack_write (action=send | update | mark_read | delete | pin | unpin)
# ============================================================


class WriteSend(BaseModel):
    """Send a new message to a channel/DM (or as a thread reply)."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["send"]
    channel: Annotated[str, Field(min_length=1, description="Channel ID, DM ID, user ID, or channel name")]
    text: Annotated[str, Field(min_length=1, description="Message text (supports Slack markdown)")]
    thread_ts: Annotated[
        str | None,
        Field(default=None, description="If set, reply in this thread"),
    ]


class WriteUpdate(BaseModel):
    """Update an existing message by ts (replaces entire text)."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["update"]
    channel: Annotated[str, Field(min_length=1, description="Channel ID where the message was posted")]
    ts: Annotated[str, Field(min_length=1, description="Timestamp of the message to update")]
    text: Annotated[str, Field(min_length=1, description="New message text")]


class WriteMarkRead(BaseModel):
    """Mark a channel or DM as read up to a timestamp."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["mark_read"]
    channel: Annotated[str, Field(min_length=1, description="Channel or DM ID to mark as read")]
    ts: Annotated[str, Field(min_length=1, description="Timestamp of the last read message")]


class WriteDelete(BaseModel):
    """Delete a Slack message by channel and timestamp."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["delete"]
    channel: Annotated[str, Field(min_length=1, description="Channel ID where the message was posted")]
    ts: Annotated[str, Field(min_length=1, description="Timestamp of the message to delete")]
    confirm: Annotated[Literal[True], Field(description="Must be true to confirm deletion")]


class WritePin(BaseModel):
    """Pin a Slack message to a channel."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["pin"]
    channel: Annotated[str, Field(min_length=1, description="Channel ID where the message lives")]
    ts: Annotated[str, Field(min_length=1, description="Timestamp of the message to pin")]


class WriteUnpin(BaseModel):
    """Unpin a Slack message from a channel."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["unpin"]
    channel: Annotated[str, Field(min_length=1, description="Channel ID where the message lives")]
    ts: Annotated[str, Field(min_length=1, description="Timestamp of the message to unpin")]


SlackWritePayload = Annotated[
    Union[WriteSend, WriteUpdate, WriteMarkRead, WriteDelete, WritePin, WriteUnpin],
    Field(discriminator="action"),
]


# ============================================================
# slack_files (action=list | download | get_by_id | upload)
# ============================================================


class FilesList(BaseModel):
    """List file attachments on a Slack message.

    XOR: provide either ``url`` OR (``channel`` AND ``ts``), not both, not neither.

    This is the only place in the intent rewrite where Pydantic's discriminated
    union isn't enough. The ``action`` discriminator routes to ``FilesList`` vs
    ``FilesDownload`` cleanly, but within ``FilesList`` we need a second-level
    XOR constraint: url XOR (channel+ts). Standard Pydantic field-level
    validation cannot express this — all three fields are ``str | None``, so
    any combination passes field validation. We use ``@model_validator(mode='after')``
    to check the four cases (neither, both, partial channel-without-ts, valid)
    and raise ``ValueError`` with a message that names the offending fields.
    """

    model_config = ConfigDict(extra="forbid")

    action: Literal["list"]
    url: Annotated[str | None, Field(default=None, description="Slack permalink (use OR channel+ts)")]
    channel: Annotated[str | None, Field(default=None, description="Channel ID (with ts)")]
    ts: Annotated[str | None, Field(default=None, description="Message timestamp (with channel)")]

    @model_validator(mode="after")
    def _exactly_one_input_shape(self) -> "FilesList":
        has_url = self.url is not None and len(self.url) > 0
        has_channel_ts = (
            self.channel is not None and len(self.channel) > 0
            and self.ts is not None and len(self.ts) > 0
        )
        has_partial_channel_ts = (
            (self.channel is not None and len(self.channel) > 0)
            != (self.ts is not None and len(self.ts) > 0)
        )

        if has_url and has_channel_ts:
            raise ValueError(
                "Provide exactly one of: `url`, OR `channel`+`ts` together — not both."
            )
        if not has_url and not has_channel_ts:
            if has_partial_channel_ts:
                raise ValueError(
                    "`channel` and `ts` must be provided together. "
                    "Either both, or use `url` instead."
                )
            raise ValueError(
                "Provide either `url` OR (`channel` AND `ts`)."
            )
        return self


class FilesDownload(BaseModel):
    """Download a file by ID."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["download"]
    file_id: Annotated[str, Field(min_length=1, description="Slack file ID")]
    save_dir: Annotated[
        str | None,
        Field(default=None, description="Defaults to a temp dir"),
    ]


class FilesGetById(BaseModel):
    """Fetch Slack file metadata by ID without downloading bytes."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["get_by_id"]
    file_id: Annotated[str, Field(min_length=1, description="Slack file ID")]


class FilesUpload(BaseModel):
    """Upload a local file to a Slack channel, DM, or thread."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["upload"]
    channel: Annotated[str, Field(min_length=1, description="Channel ID, DM ID, or user ID")]
    file_path: Annotated[str, Field(min_length=1, description="Local path to the file to upload")]
    title: Annotated[str | None, Field(default=None, description="Optional file title; defaults to filename")]
    initial_comment: Annotated[
        str | None,
        Field(default=None, description="Optional message sent alongside the file"),
    ]
    thread_ts: Annotated[
        str | None,
        Field(default=None, description="If set, upload as a thread reply"),
    ]


SlackFilesPayload = Annotated[
    Union[FilesList, FilesDownload, FilesGetById, FilesUpload],
    Field(discriminator="action"),
]


# ============================================================
# slack_read (source=channel | channels | thread | link)
# ============================================================


class ReadChannel(BaseModel):
    """Read messages from a single channel/DM."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["channel"]
    channel: Annotated[str, Field(min_length=1, description="Channel ID, DM ID, user ID, or channel name")]
    limit: Annotated[int, Field(default=20, ge=1, le=100, description="Max messages")]
    oldest: Annotated[str | None, Field(default=None, description=f"Time floor — {_TIME_FMT}.")]
    latest: Annotated[str | None, Field(default=None, description="Time ceiling")]
    cursor: Annotated[str | None, Field(default=None, description="Opaque continuation token from previous call")]


class ReadChannels(BaseModel):
    """Read messages from multiple channels in parallel."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["channels"]
    channels: Annotated[list[str], Field(min_length=1, description="Channel IDs")]
    oldest: Annotated[str | None, Field(default=None, description=f"Time floor — {_TIME_FMT}.")]
    limit_per_channel: Annotated[int, Field(default=15, ge=1, le=100)]
    include_threads: Annotated[bool, Field(default=False, description="Inline thread replies")]


class ReadThread(BaseModel):
    """Read replies in a thread."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["thread"]
    channel: Annotated[str, Field(min_length=1)]
    thread_ts: Annotated[str, Field(min_length=1, description="Parent message timestamp")]
    limit: Annotated[int, Field(default=50, ge=1, le=100)]


class ReadLink(BaseModel):
    """Read a message + its thread by Slack permalink."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["link"]
    url: Annotated[str, Field(min_length=1, description="Slack permalink URL")]


SlackReadPayload = Annotated[
    Union[ReadChannel, ReadChannels, ReadThread, ReadLink],
    Field(discriminator="source"),
]


# ============================================================
# slack_lookup (type=user | users | channel | channels)
# ============================================================


class LookupUser(BaseModel):
    """Find a single user by name. Returns profile + dm_channel_id."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["user"]
    query: Annotated[str, Field(min_length=1, description="Display name or partial name")]


class LookupUsers(BaseModel):
    """Search users by name (multiple matches)."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["users"]
    query: Annotated[str, Field(min_length=1, description="Display name or partial name")]
    limit: Annotated[int, Field(default=10, ge=1, le=50)]


class LookupChannel(BaseModel):
    """Find a single channel by name. Returns channel_id + metadata."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["channel"]
    query: Annotated[str, Field(min_length=1, description="Channel name (with or without leading #)")]


class LookupChannels(BaseModel):
    """Search channels by name (multiple matches)."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["channels"]
    query: Annotated[str, Field(min_length=1, description="Channel name (partial)")]
    limit: Annotated[int, Field(default=10, ge=1, le=50)]


SlackLookupPayload = Annotated[
    Union[LookupUser, LookupUsers, LookupChannel, LookupChannels],
    Field(discriminator="type"),
]


# ============================================================
# slack_catch_up (no discriminator — single intent shape)
# ============================================================
#
# Unlike the other tools, slack_catch_up has only one shape, so there's
# no discriminator field. We still wrap the parameters in a Pydantic
# model for surface consistency: every tool takes a `payload={...}`
# argument so adopters learn one calling convention.


class SlackCatchUpPayload(BaseModel):
    """'What did I miss since X?' — composes DMs, mentions, channel activity."""

    model_config = ConfigDict(extra="forbid")

    since: Annotated[str, Field(min_length=1, description=f"Time floor — {_TIME_FMT}.")]
    until: Annotated[str | None, Field(default=None, min_length=1, description=f"Time ceiling (optional, exclusive) — {_TIME_FMT}. Omit for through-now. When set, broadens the channel-activity pool to all member channels (see README).")]
    channels: Annotated[list[Annotated[str, Field(min_length=1, max_length=100)]] | None, Field(default=None, max_length=4000, description="Optional activity channel IDs, scoped BEFORE paging. Pass curated sidebar channels here; DM requests/mentions remain global. Empty list disables scoped activity, not include_recent_dms.")]
    include_recent_dms: Annotated[bool, Field(default=False, description="Return all active one-to-one and group DMs (im/mpim) in dm_activity, regardless of sidebar scope, latest sender or reply status. Channels stay scoped separately. Reuse on every continuation; follow next_cursor and each truncated history cursor.")]
    cursor: Annotated[str | None, Field(default=None, min_length=1, max_length=1000000, description="Opaque next_cursor from a previous catch-up page. Reuse the SAME since/until; continuation pages return activity only.")]
    obligation_cursor: Annotated[str | None, Field(default=None, min_length=1, max_length=16000000, description="Signed next_obligation_cursor for deferred global DMs, mentions and participated-thread updates. Reuse the same since/until and auth. Follow independently of channel cursor; do not send both.")]
    limit_per_channel: Annotated[int, Field(default=15, ge=1, le=100, description="Max messages per channel/DM activity sample; truncated histories include a slack_read cursor")]
    max_total: Annotated[int, Field(default=50, ge=1, le=500, description="Cap on returned DM-request/mention/participated-thread/active-conversation entries; quiet conversations do not consume it. Activity overflow (including recent DMs) uses next_cursor; global requests use next_obligation_cursor.")]
    aggregate_threads: Annotated[bool, Field(default=False, description="If true, thread parents return summary instead of inline replies")]
    format: Annotated[str, Field(default="markdown", description="Output format: 'markdown' (default) or 'json'")]

    @model_validator(mode="after")
    def _separate_continuations(self) -> "SlackCatchUpPayload":
        if self.cursor and self.obligation_cursor:
            raise ValueError("Follow channel cursor and obligation_cursor independently, not together.")
        return self


# ============================================================
# slack_sections — surface user's sidebar sections (issue #26)
# ============================================================


class SlackSectionsPayload(BaseModel):
    """Returns the user's Slack sidebar sections (user-created + Starred)."""

    model_config = ConfigDict(extra="forbid")

    name_filter: Annotated[
        str | None,
        Field(
            default=None,
            min_length=1,
            description=(
                "Optional case-insensitive full-string match against section "
                "names. Leading/trailing whitespace is stripped from both the "
                "filter and section names before comparison. Omit to return "
                "all sections. Returns an empty list if no section matches."
            ),
        ),
    ]
