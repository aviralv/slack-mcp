"""Read-side intent tools: slack_read, slack_search, slack_saved, slack_catch_up, slack_lookup.

Pattern: each tool is implemented as a plain async `_<tool>_impl(...)`
function (testable without FastMCP) and registered via a thin
`@mcp.tool`-decorated wrapper in `register_reads`.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json as _json
import logging
import re
import time
from dataclasses import dataclass
from typing import Annotated, Literal

import httpx
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from slack_mcp.intent._helpers import (
    _NAMED_REACTIONS,
    CATCH_UP_SEMAPHORE,
    MAX_CHANNELS_TO_SCAN,
    MAX_MENTIONS_TO_RESOLVE,
    _attachments_json,
    _catch_up_search_date,
    _clamp,
    _files_json,
    _format_messages_json,
    _format_ts,
    _format_ts_date,
    _get_caches,
    _get_cb,
    _get_deps,
    _iso_ts,
    _parse_time_limit,
    _parse_retry_after,
    _resolve_user_names,
    _slack_call,
    _slack_call_with_client,
    _unescape_slack_text,
    _wrap_untrusted,
)
from slack_mcp.intent.schemas import (
    LookupChannel,
    LookupChannels,
    LookupUser,
    LookupUsers,
    ReadChannel,
    ReadChannels,
    ReadLink,
    ReadThread,
    SlackCatchUpPayload,
    SlackLookupPayload,
    SlackReadPayload,
    SlackSectionsPayload,
)
from slack_mcp.slack_client import SlackAPIError, SlackClient


# Slack user-id shape (issue #16). Slack publishes no length contract for
# user IDs, so the regex stays permissive on the upper bound. ``W`` prefix
# is used in Enterprise Grid workspaces.
_USER_ID_RE = re.compile(r"^[UW][A-Z0-9]{8,}$")
# Mention form copied verbatim from slack_read message bodies.
_MENTION_RE = re.compile(r"^<@([UW][A-Z0-9]{8,})>$")
_CHANNEL_ID_RE = re.compile(r"^[CDG][A-Z0-9]+$")

# Issue #26 — slack_sections. Paginate up to MAX_PAGES; Slack max page=1000.
_SECTIONS_MAX_PAGES = 50
_SECTIONS_PAGE_LIMIT = "1000"
_USER_MEANINGFUL_SECTION_TYPES = {"standard", "stars"}
# Slack's built-in (non-user-created) section types. Always dropped from
# `slack_sections()` output; counted in `meta.dropped` per-type.
_KNOWN_BUILTIN_SECTION_TYPES = {
    "channels",
    "direct_messages",
    "slack_connect",
    "salesforce_records",
    "recent_apps",
    "agents",
}
# Canonical name to synthesise when Slack returns an empty `name` field
# for a known built-in section type. Only entries here are synthesised;
# unknown types with empty name pass through as "".
_BUILTIN_SECTION_NAMES = {"stars": "Starred"}
# Maps `stars.list` items' authoritative `type` field to the 3-value enum
# standardised in PRs #22/#24. Slack's API returns `group` for MPIMs here;
# everywhere else in this codebase MPIMs are called `mpim`.
_STARS_TYPE_TO_CHANNEL_TYPE = {
    "channel": "channel",
    "im": "im",
    "group": "mpim",
}
# Slack channel ID prefix → channel_type. `G` is ambiguous in pre-2019
# workspaces (legacy private channel) — caller-side disambiguation is
# requested via the `disambiguation_required` flag on each member.
_PREFIX_TO_CHANNEL_TYPE = {
    "C": "channel",
    "D": "im",
    "G": "mpim",
}


def _encode_catch_up_cursor(channels: list[str], since: float, until: float | None,
                            incomplete: bool = False) -> str | None:
    if not channels:
        return None
    data = _json.dumps({"channels": channels, "since": since, "until": until,
                        "incomplete": incomplete}).encode()
    return "catch-up:" + base64.urlsafe_b64encode(data).decode()


def _decode_catch_up_cursor(cursor: str, since: float, until: float | None) -> tuple[list[str], bool]:
    try:
        if not cursor.startswith("catch-up:") or len(cursor) > 1_000_000:
            raise ValueError("Invalid cursor shape")
        data = _json.loads(base64.b64decode(cursor[9:], altchars=b"-_", validate=True))
        channels = data["channels"]
        if data["since"] != since or data["until"] != until:
            raise ValueError("Cursor belongs to a different time window")
        if (not isinstance(channels, list) or not channels or len(channels) > 4000
                or any(not isinstance(cid, str) or not cid.startswith(("C", "D", "G"))
                       or len(cid) > 100 for cid in channels)):
            raise ValueError("Invalid channel queue")
        incomplete = data.get("incomplete", False)
        if not isinstance(incomplete, bool):
            raise ValueError("Invalid completeness state")
        return list(dict.fromkeys(channels)), incomplete
    except (ValueError, TypeError, KeyError, UnicodeError) as exc:
        raise ToolError("Invalid catch-up cursor; reuse next_cursor with the same since/until.") from exc


def _rate_metadata(exc: Exception) -> dict:
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
        return {"error_code": "rate_limited", "retry_after_s": _parse_retry_after(exc.response.headers.get("Retry-After"))}
    return {}


def _message_thread_ts(message: dict) -> str:
    direct = message.get("thread_ts")
    match = re.search(r"(?:[?&])thread_ts=([\d.]+)", message.get("permalink", "") or "")
    value = str(direct or (match.group(1) if match else message.get("ts", "")))
    if not (0 < float(value) < float("inf")):
        raise ValueError("Invalid message/thread timestamp")
    return value


def _usergroup_refs(text: str) -> set[str]:
    # Current search responses use <@S...>; older messages use subteam tags.
    # IDs become user groups only after intersection with verified membership.
    text = _unescape_slack_text(text)
    return set(re.findall(r"<@([^>|]+)>", text)) | set(re.findall(r"<!subteam\^([^|>]+)", text))


def _encode_obligation_cursor(items: list[dict], since: float, until: float | None,
                              user_id: str, incomplete: bool, key: str) -> str | None:
    if not items:
        return None
    payload = _json.dumps({"items": items, "since": since, "until": until,
                           "user_id": user_id, "incomplete": incomplete}).encode()
    encoded = base64.urlsafe_b64encode(payload).decode()
    signature = hmac.new(key.encode(), payload, hashlib.sha256).hexdigest()
    return f"obligations:{signature}:{encoded}"


def _decode_obligation_cursor(cursor: str, since: float, until: float | None, key: str) -> dict:
    try:
        if len(cursor) > 16_000_000:
            raise ValueError("Cursor too large")
        prefix, signature, encoded = cursor.split(":", 2)
        payload = base64.b64decode(encoded, altchars=b"-_", validate=True)
        expected = hmac.new(key.encode(), payload, hashlib.sha256).hexdigest()
        if prefix != "obligations" or not hmac.compare_digest(signature, expected):
            raise ValueError("Cursor signature mismatch")
        data = _json.loads(payload)
        if data["since"] != since or data["until"] != until:
            raise ValueError("Cursor belongs to a different window")
        items = data["items"]
        if (not isinstance(items, list) or not items or len(items) > 40_000
                or not isinstance(data["incomplete"], bool) or not isinstance(data["user_id"], str)):
            raise ValueError("Invalid queue")
        for item in items:
            cid = item["channel_id"]
            if not isinstance(cid, str) or not cid.startswith(("C", "D", "G")) or len(cid) > 100:
                raise ValueError("Invalid channel ID")
            if item["kind"] not in ("dm", "mention", "participation"):
                raise ValueError("Invalid obligation kind")
            if item["kind"] == "mention":
                if item["trigger"] not in ("direct", "usergroup", "channel", "here"):
                    raise ValueError("Invalid mention trigger")
                if item["trigger"] == "usergroup":
                    ids = item.get("usergroup_ids")
                    if (not isinstance(ids, list) or not ids or len(ids) > 1000
                            or any(not isinstance(gid, str) or len(gid) > 100 for gid in ids)):
                        raise ValueError("Invalid user-group provenance")
            if item["kind"] in ("mention", "participation"):
                for field in (("ts", "thread_ts") if item["kind"] == "mention" else ("last_participation_ts", "thread_ts")):
                    if (not isinstance(item[field], str) or len(item[field]) > 32
                            or not (0 < float(item[field]) < float("inf"))):
                        raise ValueError("Invalid timestamp")
        return data
    except (ValueError, TypeError, KeyError, UnicodeError) as exc:
        raise ToolError("Invalid obligation cursor; reuse next_obligation_cursor with the same window/auth.") from exc


def _mention_cursor_item(candidate: dict) -> dict:
    result = {"kind": "mention", **{key: candidate[key] for key in
              ("channel_id", "ts", "thread_ts", "trigger")}}
    if candidate["trigger"] == "usergroup":
        result["usergroup_ids"] = candidate["usergroup_ids"]
    return result


@dataclass(frozen=True)
class _ThreadResolution:
    """Result of one ``conversations.replies`` resolution attempt.

    Used by ``slack_catch_up`` (issue #9) so the loop downstream can tell
    "we have messages" from "we hit rate limit" from "we hit some other
    error". A magic-string sentinel in a ``list | None`` slot was the v1
    plan and got rejected for being hard to reason about.
    """

    status: Literal["ok", "unverified_rate_limited", "unverified_error"]
    messages: list[dict] | None  # populated when status == "ok"
    retry_after_s: int | None = None
    complete: bool = True
    pages_fetched: int = 0


# slack_read message-dict shape (issue #29). Prior inline builders emitted
# only {ts, user_id, user_name, text, ...} and silently dropped attachments
# and files — hiding forwarded-message content (which arrives as
# attachments[is_msg_unfurl]=true) from every read-tool consumer. Callers
# add the two fields via the _attachments_json / _files_json helpers on the
# messages they build, matching the existing _format_messages_json shape.
def _read_extras(m: dict) -> dict:
    """Return {attachments?, files?} for a Slack message, empty if neither present."""
    extras: dict = {}
    attachments = m.get("attachments", [])
    if attachments:
        att_list = _attachments_json(attachments)
        if att_list:
            extras["attachments"] = att_list
    files = m.get("files", [])
    if files:
        extras["files"] = _files_json(files)
    return extras


async def _slack_search_impl(
    ctx: Context,
    query: str,
    count: int = 20,
    sort: str = "timestamp",
    search_type: str = "messages",
) -> str:
    """Search Slack messages and files (FastMCP-independent body)."""
    auth, config = _get_deps(ctx)
    _, usr_cache = _get_caches(ctx)
    msgs: list[dict] = []
    files: list[dict] = []

    if search_type in ("messages", "both"):
        data = await _slack_call(
            auth, config, "search.messages",
            query=query, count=str(_clamp(count)), sort=sort,
        )
        raw_matches = data.get("messages", {}).get("matches", [])

        # Issue #20: search.messages returns `channel.name = <other-user-id>`
        # for 1:1 DMs (is_im). Resolve those user_ids to display names so
        # callers don't have to follow up with slack_lookup / slack_read.
        # Group DMs (is_mpim) already return a synthesized `mpdm-...` name.
        dm_user_ids: set[str] = set()
        for m in raw_matches:
            ch = m.get("channel", {}) or {}
            if ch.get("is_im"):
                # For IMs the `name` field carries the other user's user_id.
                # `channel.user` is not consistently present on search hits.
                uid = ch.get("user") or ch.get("name") or ""
                if uid:
                    dm_user_ids.add(uid)
        dm_names = await _resolve_user_names(
            auth, config, dm_user_ids, cache=usr_cache,
        )

        for m in raw_matches:
            ch = m.get("channel", {}) or {}
            ch_id = ch.get("id", "")
            raw_name = ch.get("name", "")
            # Issue #21: explicit channel_type so callers don't have to
            # parse prefixes (`mpdm-`, `DM with `) to dispatch on shape.
            if ch.get("is_im"):
                channel_type = "im"
                uid = ch.get("user") or raw_name
                display = dm_names.get(uid, uid)
                channel_name = f"DM with {display}"
            elif ch.get("is_mpim"):
                channel_type = "mpim"
                channel_name = raw_name or ch_id or "unknown"
            else:
                channel_type = "channel"
                channel_name = raw_name or "unknown"
            msgs.append({
                "channel_id": ch_id,
                "channel_name": channel_name,
                "channel_type": channel_type,
                "user": m.get("username", m.get("user", "unknown")),
                "text": _unescape_slack_text(m.get("text", "")),
                "ts": m.get("ts", ""),
                "ts_iso": _iso_ts(m.get("ts", "")),
                "permalink": m.get("permalink", ""),
            })

    if search_type in ("files", "both"):
        data = await _slack_call(
            auth, config, "search.files",
            query=query, count=str(_clamp(count)),
        )
        for f in data.get("files", {}).get("matches", []):
            files.append({
                "name": f.get("name", "unnamed"),
                "filetype": f.get("filetype", ""),
                "url": f.get("url_private", ""),
                "user": f.get("user", "unknown"),
            })

    return _wrap_untrusted(_json.dumps({
        "type": "search_results",
        "messages": msgs,
        "files": files,
    }, indent=2))


async def _slack_saved_impl(
    ctx: Context,
    limit: int = 20,
) -> str:
    """List 'Save for later' items (covers reminders via due dates)."""
    auth, config = _get_deps(ctx)
    data = await _slack_call(auth, config, "saved.list", limit=str(_clamp(limit, hi=50)))
    items = data.get("saved_items", [])

    out: list[dict] = []
    for item in items:
        channel_id = item.get("item_id", "")
        ts = item.get("ts", "")
        entry: dict = {
            "channel_id": channel_id,
            "ts": ts,
            "ts_iso": _iso_ts(ts),
            "state": item.get("state", ""),
            "date_due": item.get("date_due", 0),
            "date_snoozed_until": item.get("date_snoozed_until", 0),
            "user_name": None,
            "text": None,
        }
        if item.get("item_type") == "message" and ts:
            try:
                msg_data = await _slack_call(
                    auth, config, "conversations.history",
                    channel=channel_id, oldest=ts, latest=ts,
                    inclusive="true", limit="1",
                )
                msgs = msg_data.get("messages", [])
                if msgs:
                    user_id = msgs[0].get("user", "unknown")
                    try:
                        info = await _slack_call(auth, config, "users.info", user=user_id)
                        entry["user_name"] = (
                            info.get("user", {}).get("profile", {}).get("real_name", user_id)
                        )
                    except Exception:
                        entry["user_name"] = user_id
                    entry["text"] = _unescape_slack_text(msgs[0].get("text", ""))[:200]
            except Exception:
                pass
        out.append(entry)

    return _wrap_untrusted(_json.dumps({
        "type": "saved_items",
        "items": out,
    }, indent=2))


async def _slack_read_impl(
    ctx: Context,
    payload: SlackReadPayload,
) -> str:
    """Read messages from various sources (FastMCP-independent body).

    Tasks 9-10 implement the channels/thread/link variants.
    """
    auth, config = _get_deps(ctx)
    _, usr_cache = _get_caches(ctx)

    if isinstance(payload, ReadChannel):
        channel = payload.channel
        if _USER_ID_RE.match(channel):
            dm = await _slack_call(auth, config, "conversations.open", users=channel)
            channel = dm.get("channel", {}).get("id")
            if not channel:
                raise ToolError(f"Could not open DM for user {payload.channel}")
        elif not _CHANNEL_ID_RE.match(channel):
            name_clean = channel.lstrip("#")
            conv_data = await _slack_call(
                auth, config, "conversations.list",
                types="public_channel,private_channel", limit="200",
            )
            for ch in conv_data.get("channels", []):
                if ch.get("name", "").lower() == name_clean.lower():
                    channel = ch.get("id") or channel
                    break
            else:
                raise ToolError(
                    f"Could not resolve channel name {payload.channel!r}. "
                    "Pass a channel ID or a resolvable #channel name."
                )

        params: dict = {"channel": channel, "limit": str(payload.limit)}
        if payload.oldest:
            parsed = _parse_time_limit(payload.oldest)
            if parsed:
                params["oldest"] = parsed
        if payload.latest:
            parsed = _parse_time_limit(payload.latest)
            if parsed:
                params["latest"] = parsed
        if payload.cursor:
            if not payload.cursor.startswith("channel:"):
                raise ValueError(
                    f"Cursor was issued for a different source: {payload.cursor!r}. "
                    "Pass the cursor returned by source='channel' only."
                )
            params["cursor"] = payload.cursor.removeprefix("channel:")

        data = await _slack_call(auth, config, "conversations.history", **params)
        messages = data.get("messages", [])

        user_ids = {m.get("user") for m in messages if m.get("user")}
        users = await _resolve_user_names(auth, config, user_ids, cache=usr_cache)

        next_cursor = data.get("response_metadata", {}).get("next_cursor")
        return _wrap_untrusted(_json.dumps({
            "type": "messages",
            "channel_id": channel,
            "messages": [
                {
                    "ts": m.get("ts", ""),
                    "ts_iso": _iso_ts(m.get("ts", "")),
                    "user_id": m.get("user", ""),
                    "user_name": users.get(m.get("user", ""), m.get("user", "")),
                    "text": _unescape_slack_text(m.get("text", "")),
                    "thread_ts": m.get("thread_ts"),
                    "reply_count": m.get("reply_count", 0),
                    **_read_extras(m),
                }
                for m in messages
            ],
            "next_cursor": f"channel:{next_cursor}" if next_cursor else None,
        }, indent=2))

    if isinstance(payload, ReadChannels):
        cb = _get_cb(ctx)
        xoxc, d_cookie = await asyncio.to_thread(auth.get_credentials)
        sem = asyncio.Semaphore(10)  # matches existing slack_batch_history semaphore

        async with SlackClient(config.base_url, xoxc, d_cookie, cb=cb) as client:
            async def fetch_one(ch_id: str) -> tuple[str, list[dict], str | None]:
                async with sem:
                    params: dict = {"channel": ch_id, "limit": str(payload.limit_per_channel)}
                    if payload.oldest:
                        parsed = _parse_time_limit(payload.oldest)
                        if parsed:
                            params["oldest"] = parsed
                    try:
                        data = await _slack_call_with_client(client, "conversations.history", **params)
                        return (
                            ch_id,
                            data.get("messages", []),
                            data.get("response_metadata", {}).get("next_cursor"),
                        )
                    except Exception:
                        return ch_id, [], None

            async def fetch_name(ch_id: str) -> tuple[str, str, str]:
                async with sem:
                    try:
                        data = await _slack_call_with_client(client, "conversations.info", channel=ch_id)
                        ch_info = data.get("channel", {})
                        name = ch_info.get("name") or ch_id
                        prefix = "" if ch_info.get("is_mpim") else "#"
                        if ch_info.get("is_im"):
                            return ch_id, f"DM ({ch_id})", "im"
                        if ch_info.get("is_mpim"):
                            return ch_id, f"{prefix}{name}", "mpim"
                        return ch_id, f"{prefix}{name}", "channel"
                    except Exception:
                        return ch_id, ch_id, "channel"

            results = await asyncio.gather(*(fetch_one(cid) for cid in payload.channels))
            names = await asyncio.gather(*(fetch_name(cid) for cid in payload.channels))
            name_map = {ch_id: name for ch_id, name, _ in names}
            type_map = {ch_id: ch_type for ch_id, _, ch_type in names}

            all_user_ids: set[str] = set()
            for _, msgs, _ in results:
                for m in msgs:
                    if m.get("user"):
                        all_user_ids.add(m["user"])
            users = await _resolve_user_names(
                auth, config, all_user_ids, client=client, cache=usr_cache,
            )

        channels_out: dict[str, dict] = {}
        next_cursors: dict[str, str] = {}
        for ch_id, msgs, next_cursor in results:
            channels_out[ch_id] = {
                "name": name_map.get(ch_id, ch_id),
                "channel_type": type_map.get(ch_id, "channel"),
                "messages": [
                    {
                        "ts": m.get("ts", ""),
                        "ts_iso": _iso_ts(m.get("ts", "")),
                        "user_id": m.get("user", ""),
                        "user_name": users.get(m.get("user", ""), m.get("user", "")),
                        "text": _unescape_slack_text(m.get("text", "")),
                        "thread_ts": m.get("thread_ts"),
                        "reply_count": m.get("reply_count", 0),
                        **_read_extras(m),
                    }
                    for m in msgs
                ],
            }
            if next_cursor:
                next_cursors[ch_id] = f"channels:{next_cursor}"

        return _wrap_untrusted(_json.dumps({
            "type": "messages_by_channel",
            "channels": channels_out,
            "next_cursors": next_cursors,
        }, indent=2))

    if isinstance(payload, ReadThread):
        data = await _slack_call(
            auth, config, "conversations.replies",
            channel=payload.channel, ts=payload.thread_ts, limit=str(payload.limit),
        )
        messages = data.get("messages", [])
        user_ids = {m.get("user") for m in messages if m.get("user")}
        users = await _resolve_user_names(auth, config, user_ids, cache=usr_cache)

        return _wrap_untrusted(_json.dumps({
            "type": "thread",
            "channel_id": payload.channel,
            "thread_ts": payload.thread_ts,
            "messages": [
                {
                    "ts": m.get("ts", ""),
                    "ts_iso": _iso_ts(m.get("ts", "")),
                    "user_id": m.get("user", ""),
                    "user_name": users.get(m.get("user", ""), m.get("user", "")),
                    "text": _unescape_slack_text(m.get("text", "")),
                    **_read_extras(m),
                }
                for m in messages
            ],
        }, indent=2))

    if isinstance(payload, ReadLink):
        match = re.search(r"archives/([A-Z0-9]+)/p(\d+)", payload.url)
        if not match:
            raise ToolError(f"Could not parse Slack link: {payload.url}")

        channel_id = match.group(1)
        raw_ts = match.group(2)
        ts = raw_ts[:-6] + "." + raw_ts[-6:]

        # Slack's "Copy link" on a thread reply produces a URL with
        # ?thread_ts=<parent_ts>&cid=<channel>. When present, we have to
        # fetch via conversations.replies — conversations.history only
        # surfaces top-level messages, not thread replies.
        thread_ts_match = re.search(r"thread_ts=([\d.]+)", payload.url)
        url_thread_ts = thread_ts_match.group(1) if thread_ts_match else None

        msg: dict | None = None
        thread_messages: list[dict] = []

        if url_thread_ts and url_thread_ts != ts:
            # Permalink points to a reply within a thread. Fetch the thread
            # and locate the specific reply by ts.
            tdata = await _slack_call(
                auth, config, "conversations.replies",
                channel=channel_id, ts=url_thread_ts,
            )
            thread_messages = tdata.get("messages", [])
            for tm in thread_messages:
                if tm.get("ts") == ts:
                    msg = tm
                    break
        else:
            # Top-level message (or thread parent — same case).
            data = await _slack_call(
                auth, config, "conversations.history",
                channel=channel_id, oldest=ts, latest=ts,
                inclusive="true", limit="1",
            )
            messages = data.get("messages", [])
            if messages:
                msg = messages[0]

        if msg is None:
            return _wrap_untrusted(_json.dumps({
                "type": "linked_message",
                "channel_id": channel_id,
                "ts": ts,
                "ts_iso": _iso_ts(ts),
                "message": None,
                "thread": None,
            }, indent=2))

        user_ids: set[str] = {msg.get("user")} if msg.get("user") else set()

        # If we haven't already fetched the thread (top-level path) and the
        # message has thread replies, pull them in.
        if not thread_messages:
            thread_ts = msg.get("thread_ts")
            if thread_ts:
                tdata = await _slack_call(
                    auth, config, "conversations.replies",
                    channel=channel_id, ts=thread_ts,
                )
                thread_messages = tdata.get("messages", [])
        user_ids.update(m.get("user") for m in thread_messages if m.get("user"))

        users = await _resolve_user_names(auth, config, user_ids, cache=usr_cache)

        def _msg_dict(m: dict) -> dict:
            uid = m.get("user", "")
            return {
                "ts": m.get("ts", ""),
                "ts_iso": _iso_ts(m.get("ts", "")),
                "user_id": uid,
                "user_name": users.get(uid, uid),
                "text": _unescape_slack_text(m.get("text", "")),
                **_read_extras(m),
            }

        return _wrap_untrusted(_json.dumps({
            "type": "linked_message",
            "channel_id": channel_id,
            "ts": ts,
            "ts_iso": _iso_ts(ts),
            "message": _msg_dict(msg),
            "thread": (
                [_msg_dict(m) for m in thread_messages]
                if thread_messages and len(thread_messages) > 1
                else None
            ),
        }, indent=2))

    raise RuntimeError(f"Unknown read variant: {type(payload)!r}")


async def _slack_lookup_impl(
    ctx: Context,
    payload: SlackLookupPayload,
) -> str:
    """Resolve a name to a user or channel ID. ID resolution only — no message history."""
    auth, config = _get_deps(ctx)
    ch_cache, _ = _get_caches(ctx)

    if isinstance(payload, LookupUser):
        # Issue #16: callers regularly arrive here with a raw user_id (e.g.
        # 'UQ2629UVD') copied from a slack_read message body, where mentions
        # appear as <@UQ2629UVD>. The fuzzy name-substring search below has
        # nothing to bite on for an id-shaped query, so it returned null
        # for inputs that are unambiguously valid users. Route id-shaped
        # queries (and the <@id> mention form) directly to users.info.
        query = payload.query.strip()
        m = _MENTION_RE.match(query)
        if m:
            query = m.group(1)

        if _USER_ID_RE.match(query):
            user_obj: dict | None = None
            try:
                info = await _slack_call(auth, config, "users.info", user=query)
            except SlackAPIError as e:
                if e.error != "user_not_found":
                    # Auth, scope, rate-limit, etc. must surface — silently
                    # falling through to a name-substring search would mask
                    # the real failure mode.
                    raise
            else:
                user_obj = info.get("user") or None

            if user_obj is not None:
                profile = user_obj.get("profile", {})
                # conversations.open is also called below for the existing
                # name-substring path; keep response shape identical.
                try:
                    dm = await _slack_call(
                        auth, config, "conversations.open", users=query,
                    )
                    dm_id = dm.get("channel", {}).get("id")
                except Exception:
                    dm_id = None
                return _wrap_untrusted(_json.dumps({
                    "type": "user",
                    "user_id": query,
                    "dm_channel_id": dm_id,
                    "profile": {
                        "real_name": profile.get("real_name"),
                        "display_name": profile.get("display_name"),
                        "email": profile.get("email"),
                        "title": profile.get("title"),
                    },
                }, indent=2))
            # user_not_found ⇒ fall through to name-substring search.
            # The query *happens* to look id-shaped but isn't a real id.

        query_lower = query.lower()

        # Try stars first (fast for active contacts)
        try:
            stars = await _slack_call(auth, config, "stars.list", limit="100")
            for item in stars.get("items", []):
                if item.get("type") != "im":
                    continue
                ch = item.get("channel", {})
                user_id = ch.get("user") if isinstance(ch, dict) else None
                if not user_id:
                    continue
                info = await _slack_call(auth, config, "users.info", user=user_id)
                profile = info.get("user", {}).get("profile", {})
                name = profile.get("real_name", "") or profile.get("display_name", "")
                if query_lower in name.lower():
                    return _wrap_untrusted(_json.dumps({
                        "type": "user",
                        "user_id": user_id,
                        "dm_channel_id": ch.get("id"),
                        "profile": {
                            "real_name": profile.get("real_name"),
                            "display_name": profile.get("display_name"),
                            "email": profile.get("email"),
                            "title": profile.get("title"),
                        },
                    }, indent=2))
        except Exception:
            pass

        # Fall back to conversations.list im
        try:
            convos = await _slack_call(
                auth, config, "conversations.list",
                types="im", limit="200",
            )
            for ch in convos.get("channels", []):
                user_id = ch.get("user")
                if not user_id:
                    continue
                info = await _slack_call(auth, config, "users.info", user=user_id)
                profile = info.get("user", {}).get("profile", {})
                name = profile.get("real_name", "")
                if query_lower in name.lower():
                    return _wrap_untrusted(_json.dumps({
                        "type": "user",
                        "user_id": user_id,
                        "dm_channel_id": ch.get("id"),
                        "profile": {
                            "real_name": profile.get("real_name"),
                            "display_name": profile.get("display_name"),
                            "email": profile.get("email"),
                            "title": profile.get("title"),
                        },
                    }, indent=2))
        except Exception:
            pass

        # Final fallback: paginate users.list
        cursor: str | None = None
        while True:
            params: dict = {"limit": "200"}
            if cursor:
                params["cursor"] = cursor
            data = await _slack_call(auth, config, "users.list", **params)
            for member in data.get("members", []):
                profile = member.get("profile", {})
                name = profile.get("real_name", "")
                if query_lower in name.lower():
                    # Open DM channel for user
                    try:
                        dm = await _slack_call(
                            auth, config, "conversations.open",
                            users=member.get("id"),
                        )
                        dm_id = dm.get("channel", {}).get("id")
                    except Exception:
                        dm_id = None
                    return _wrap_untrusted(_json.dumps({
                        "type": "user",
                        "user_id": member.get("id"),
                        "dm_channel_id": dm_id,
                        "profile": {
                            "real_name": profile.get("real_name"),
                            "display_name": profile.get("display_name"),
                            "email": profile.get("email"),
                            "title": profile.get("title"),
                        },
                    }, indent=2))
            cursor = data.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                break

        return _wrap_untrusted(_json.dumps({
            "type": "user",
            "user_id": None,
            "dm_channel_id": None,
            "profile": None,
        }, indent=2))

    if isinstance(payload, LookupChannel):
        try:
            name_clean = payload.query.lstrip("#")
            data = await _slack_call(
                auth, config, "search.messages",
                query=f"in:#{name_clean}", count="1",
            )
            matches = data.get("messages", {}).get("matches", [])
            if matches:
                ch = matches[0].get("channel", {})
                ch_id = ch.get("id")
                ch_name = ch.get("name", name_clean)
                if ch_id:
                    if ch_cache:
                        ch_cache.update({name_clean: ch_id})
                    return _wrap_untrusted(_json.dumps({
                        "type": "channel",
                        "channel_id": ch_id,
                        "name": ch_name,
                        # LookupChannel filters to public_channel,private_channel
                        # via search and conversations.list, so the type is
                        # always "channel". DMs/MPDMs are not lookup targets.
                        "channel_type": "channel",
                    }, indent=2))

            # Fallback: conversations.list
            conv_data = await _slack_call(
                auth, config, "conversations.list",
                types="public_channel,private_channel", limit="200",
            )
            for ch in conv_data.get("channels", []):
                if ch.get("name", "").lower() == name_clean.lower():
                    ch_id = ch.get("id")
                    if ch_id and ch_cache:
                        ch_cache.update({name_clean: ch_id})
                    return _wrap_untrusted(_json.dumps({
                        "type": "channel",
                        "channel_id": ch_id,
                        "name": ch.get("name", name_clean),
                        "channel_type": "channel",
                    }, indent=2))
        except SlackAPIError as e:
            raise ToolError(
                f"Could not resolve channel {payload.query!r}: Slack API error on "
                f"{e.method}: {e.error}"
            ) from e
        except Exception as e:
            raise ToolError(
                f"Could not resolve channel {payload.query!r}: {e}"
            ) from e

        return _wrap_untrusted(_json.dumps({
            "type": "channel",
            "channel_id": None,
            "name": None,
            "channel_type": None,
        }, indent=2))

    if isinstance(payload, LookupUsers):
        query_lower = payload.query.lower()
        matches: list[dict] = []
        cursor: str | None = None

        while len(matches) < payload.limit:
            params: dict = {"limit": "200"}
            if cursor:
                params["cursor"] = cursor
            data = await _slack_call(auth, config, "users.list", **params)
            for member in data.get("members", []):
                if len(matches) >= payload.limit:
                    break
                profile = member.get("profile", {})
                name = profile.get("real_name", "")
                display = profile.get("display_name", "")
                if query_lower in name.lower() or query_lower in display.lower():
                    matches.append({
                        "user_id": member.get("id"),
                        "real_name": profile.get("real_name"),
                        "display_name": profile.get("display_name"),
                        "email": profile.get("email"),
                        "title": profile.get("title"),
                    })
            cursor = data.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                break

        return _wrap_untrusted(_json.dumps({
            "type": "users",
            "matches": matches,
        }, indent=2))

    if isinstance(payload, LookupChannels):
        query_lower = payload.query.lstrip("#").lower()
        ch_matches: list[dict] = []
        cursor = None

        while len(ch_matches) < payload.limit:
            params = {
                "types": "public_channel,private_channel",
                "limit": "200",
                "exclude_archived": "true",
            }
            if cursor:
                params["cursor"] = cursor
            data = await _slack_call(auth, config, "conversations.list", **params)
            for ch in data.get("channels", []):
                if len(ch_matches) >= payload.limit:
                    break
                name = ch.get("name", "")
                if query_lower in name.lower():
                    ch_matches.append({
                        "channel_id": ch.get("id"),
                        "name": name,
                        # types=public_channel,private_channel above means
                        # every match is a regular channel.
                        "channel_type": "channel",
                        "is_member": ch.get("is_member", False),
                        "is_private": ch.get("is_private", False),
                    })
            cursor = data.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                break

        return _wrap_untrusted(_json.dumps({
            "type": "channels",
            "matches": ch_matches,
        }, indent=2))

    raise RuntimeError(f"Unknown lookup variant: {type(payload)!r}")


logger = logging.getLogger(__name__)


async def _slack_catch_up_impl(
    ctx: Context,
    since: str,
    limit_per_channel: int = 15,
    max_total: int = 50,
    aggregate_threads: bool = False,
    format: str = "markdown",
    until: str | None = None,
    channels: list[str] | None = None,
    cursor: str | None = None,
    obligation_cursor: str | None = None,
    include_recent_dms: bool = False,
) -> str:
    """Catch up on Slack since a given time (FastMCP-independent body).

    ``until`` is an optional exclusive upper bound (issue #18) with the same
    accepted formats as ``since``. It bounds **matched message timestamps
    only** — channel activity, latest in-window DM activity, and mention
    candidates. DM/thread resolution also reads current replies beyond that
    window, so an already-answered request is not resurfaced. Raw match
    coverage is monotone once all independent continuations are drained;
    callers needing an as-of snapshot must filter current resolution themselves.

    Issue #23: when ``until`` is set, the channel-activity surface
    broadens to **every member channel** instead of only starred+unread.
    The default pool collapses to current-unread in practice (since
    ``stars.list`` is effectively dead post-2024), so a channel active
    in ``[since, until]`` silently disappears from a ``until=D+1`` replay
    once its messages get read. Live morning case (``until=None``) is
    unchanged — starred + unread is the correct briefing filter when no
    upper bound is given. ``channels`` scopes activity before paging, without
    restricting global DM/mention checks. Activity is paged in batches of 50;
    next_cursor preserves every deferred channel, including output overflow.
    Continuation pages return activity only, so obligations cannot starve it.
    Per-channel history is a bounded sample with slack_read-compatible cursors.
    Global searches and resolution reads paginate with explicit safety guards;
    100 mention candidates is a processing page, never a silent ceiling.
    next_obligation_cursor resumes deferred global work independently, is
    auth/window-bound, and carries earlier incomplete-source state.
    ``include_recent_dms`` adds all active IM/MPIM conversations to the paged
    activity pool regardless of sidebar scope, latest sender or resolution.
    They return separately as dm_activity; channels remain scoped as before.
    Reuse this setting on every continuation and drain history cursors too.
    """
    scan_now = time.time()
    if not since:
        raise ToolError("`since` is required (e.g., '1d', '2w', or a Unix timestamp).")

    auth, config = _get_deps(ctx)
    cb = _get_cb(ctx)
    _, usr_cache = _get_caches(ctx)

    parsed_since = _parse_time_limit(since)
    if not parsed_since:
        raise ToolError(f"Could not parse `since`: {since!r}")
    try:
        since_unix = float(parsed_since)
    except ValueError:
        raise ToolError(f"`since` did not resolve to a numeric timestamp: {parsed_since!r}")

    # `until` is optional. When provided, it acts as an exclusive upper
    # bound (mirrors slack_read's `latest`). When None, downstream code
    # treats it as "no ceiling" by omitting the parameter from Slack calls.
    until_unix: float | None = None
    if until is not None:
        parsed_until = _parse_time_limit(until)
        if not parsed_until:
            raise ToolError(f"Could not parse `until`: {until!r}")
        try:
            until_unix = float(parsed_until)
        except ValueError:
            raise ToolError(f"`until` did not resolve to a numeric timestamp: {parsed_until!r}")
        if since_unix >= until_unix:
            raise ToolError(
                f"`since` ({since_unix}) must be earlier than `until` ({until_unix})."
            )

    if cursor and obligation_cursor:
        raise ToolError("Follow channel cursor and obligation_cursor independently, not in the same call.")
    remaining_channels = None
    previous_pages_incomplete = False
    if cursor:
        remaining_channels, previous_pages_incomplete = _decode_catch_up_cursor(
            cursor, since_unix, until_unix
        )
    xoxc, d_cookie = await asyncio.to_thread(auth.get_credentials)
    obligation_key = xoxc + d_cookie
    queued_obligations = (
        _decode_obligation_cursor(obligation_cursor, since_unix, until_unix, obligation_key)
        if obligation_cursor else None
    )
    previous_obligations_incomplete = bool(queued_obligations and queued_obligations["incomplete"])
    search_date = _catch_up_search_date(parsed_since)
    limit_per_channel_clamped = _clamp(limit_per_channel, 1, 100)
    max_total_clamped = _clamp(max_total, 1, 500)

    sem = asyncio.Semaphore(CATCH_UP_SEMAPHORE)

    errors: list[dict] = []

    async with SlackClient(config.base_url, xoxc, d_cookie, cb=cb) as client:
        async def _safe(coro, on_error_scope: str, on_error_extra: dict | None = None):
            try:
                return await coro
            except Exception as e:
                entry = {"scope": on_error_scope, "reason": str(e), **_rate_metadata(e)}
                if on_error_extra:
                    entry.update(on_error_extra)
                errors.append(entry)
                return None

        async def _auth_test():
            async with sem:
                return await _slack_call_with_client(client, "auth.test")

        async def _stars():
            async with sem:
                return await _slack_call_with_client(client, "stars.list", limit="100")

        async def _unreads():
            """Paginate users.conversations to capture full membership set.

            Used for both unread detection and member-channel filtering.
            Returns a flat list of channel dicts.
            """
            async with sem:
                cache_key = hashlib.sha256(obligation_key.encode()).hexdigest()
                snapshots = ctx.request_context.lifespan_context
                snapshot = snapshots.get("catch_up_membership_snapshot")
                if ((remaining_channels is not None or queued_obligations is not None)
                        and snapshot and snapshot["auth"] == cache_key
                        and scan_now - snapshot["time"] < 300):
                    return {**snapshot["data"], "snapshot_reused": True}
                all_channels: list[dict] = []
                cursor: str | None = None
                for _ in range(20):  # 20 pages × 200 = 4000 channel cap
                    params: dict = {
                        "types": "im,mpim,public_channel,private_channel",
                        "exclude_archived": "true",
                        "limit": "200",
                    }
                    if cursor:
                        params["cursor"] = cursor
                    page = await _slack_call_with_client(
                        client, "users.conversations", **params,
                    )
                    if not isinstance(page.get("channels"), list):
                        raise ValueError("Membership discovery returned no channel list")
                    all_channels.extend(page["channels"])
                    cursor = page.get("response_metadata", {}).get("next_cursor") or None
                    if not cursor:
                        break
                result = {"channels": all_channels, "complete": not cursor, "snapshot_reused": False}
                if result["complete"]:
                    snapshots["catch_up_membership_snapshot"] = {
                        "auth": cache_key, "time": scan_now,
                        "data": {"complete": True, "channels": [
                            {key: ch[key] for key in ("id", "is_im", "is_mpim", "unread_count") if key in ch}
                            for ch in all_channels
                        ]},
                    }
                return result

        async def _search(query: str):
            if cursor or obligation_cursor:
                return {"messages": {"matches": []}, "complete": True, "pages_fetched": 0}
            search_scope = "participation" if query.startswith("from:") else "mentions"
            matches: list[dict] = []
            seen_pages: set[tuple] = set()
            complete = False
            pages_fetched = 0
            async with sem:
                for page_number in range(1, 101):
                    try:
                        raw = await _slack_call_with_client(
                            client, "search.messages", query=query, count="100",
                            sort="timestamp", page=str(page_number),
                        )
                        result = raw.get("messages", {})
                        if not isinstance(result.get("matches"), list):
                            raise ValueError("Search returned no message-match list")
                        batch = result["matches"]
                        signature = tuple((m.get("ts"), (m.get("channel") or {}).get("id")) for m in batch)
                        if batch and signature in seen_pages:
                            raise ValueError("Non-advancing search page")
                        seen_pages.add(signature)
                        matches.extend(batch)
                        pages_fetched += 1
                        paging = result.get("paging") or result.get("pagination") or {}
                        pages = paging.get("pages", paging.get("page_count"))
                        total = paging.get("total", paging.get("total_count", result.get("total")))
                        if ((pages is not None and page_number >= int(pages))
                                or (total is not None and len(matches) >= int(total))
                                or (pages is None and total is None and len(batch) < 100)):
                            complete = True
                            break
                    except Exception as exc:
                        errors.append({"scope": search_scope, "query": query,
                                       "page": page_number, "reason": str(exc), **_rate_metadata(exc)})
                        break
                else:
                    errors.append({"scope": search_scope, "query": query,
                                   "reason": "search_page_guard_exceeded"})
            return {"messages": {"matches": matches}, "complete": complete,
                    "pages_fetched": pages_fetched}

        async def _groups():
            if cursor:
                return {"usergroups": []}
            async with sem:
                data = await _slack_call_with_client(client, "usergroups.list", include_users="true")
                groups = data.get("usergroups")
                if not isinstance(groups, list) or any(
                    not isinstance(g.get("users"), list) or not g.get("id")
                    or not re.fullmatch(r"[A-Za-z0-9_-]+", g.get("handle", "")) for g in groups
                ):
                    raise ValueError("User-group membership response is incomplete")
                return data

        auth_data, stars_data, unreads_data, s_direct, s_channel, s_here, groups_data = await asyncio.gather(
            _safe(_auth_test(), "discovery", {"step": "auth.test"}),
            _safe(_stars(), "discovery", {"step": "stars.list"}),
            _safe(_unreads(), "discovery", {"step": "users.conversations"}),
            _safe(_search(f"to:me after:{search_date}"), "mentions", {"query": "to:me"}),
            _safe(_search(f"@channel after:{search_date}"), "mentions", {"query": "@channel"}),
            _safe(_search(f"@here after:{search_date}"), "mentions", {"query": "@here"}),
            _safe(_groups(), "discovery", {"step": "usergroups.list"}),
        )

        if not auth_data or "user_id" not in auth_data:
            raise ToolError("auth.test failed — cannot determine current user.")
        my_user_id = auth_data["user_id"]
        if queued_obligations and queued_obligations["user_id"] != my_user_id:
            raise ToolError("Obligation cursor belongs to a different Slack user; start a fresh scan.")
        own_groups = {
            group["id"]: group["handle"] for group in (groups_data or {}).get("usergroups", [])
            if my_user_id in group["users"] and not group.get("date_delete")
        }
        group_membership_complete = groups_data is not None
        if len(own_groups) > 100:
            errors.append({"scope": "discovery", "reason": "usergroup_query_guard_exceeded"})
            group_membership_complete = False
        queried_groups = list(sorted(own_groups))[:100]
        own_since = str(scan_now - 48 * 3600)
        own_query = f"from:{my_user_id} after:{_catch_up_search_date(own_since)}"
        extra_results = await asyncio.gather(
            _safe(_search(own_query), "participation", {"query": "own_posts"}),
            *(_safe(_search(f"@{own_groups[gid]} after:{search_date}"), "mentions",
                    {"query": "usergroup", "usergroup_id": gid}) for gid in queried_groups),
        )
        s_own = extra_results[0]
        group_search_results = dict(zip(queried_groups, extra_results[1:]))

        # Stars / unreads results are used in later tasks; for now just record empties.
        starred_ch_ids: set[str] = set()
        starred_dm_ids: set[str] = set()
        if stars_data:
            for item in stars_data.get("items", []):
                t = item.get("type")
                ch = item.get("channel") if isinstance(item.get("channel"), dict) else {}
                cid = ch.get("id") if isinstance(ch, dict) else None
                if not cid:
                    continue
                if t == "im":
                    starred_dm_ids.add(cid)
                elif t in ("channel", "group", "mpim"):
                    starred_ch_ids.add(cid)

        unread_ch_ids: set[str] = set()
        unread_dm_ids: set[str] = set()
        # member_channel_ids is the set of all channels (incl. DMs/mpims)
        # the user is currently a member of. Used to filter out mentions
        # in public channels the user can read but never joined.
        member_channel_ids: set[str] = set()
        member_dm_ids: set[str] = set()
        dm_types: dict[str, str] = {}
        if unreads_data:
            for ch in unreads_data.get("channels", []):
                cid = ch.get("id", "")
                if not cid:
                    continue
                member_channel_ids.add(cid)
                if ch.get("is_im") or ch.get("is_mpim"):
                    member_dm_ids.add(cid)
                    dm_types[cid] = "mpim" if ch.get("is_mpim") else "im"
                if ch.get("unread_count", 0) <= 0:
                    continue
                if ch.get("is_im"):
                    unread_dm_ids.add(cid)
                else:
                    unread_ch_ids.add(cid)

        # Drop starred channels the user is no longer a member of
        # (left or removed). Starred DMs always pass — DM membership
        # is implicit.
        starred_ch_ids = {cid for cid in starred_ch_ids if cid in member_channel_ids}

        # Archived sidebar targets are absent from exclude_archived membership
        # discovery. Verify their metadata rather than silently dropping them;
        # public archives and member-private archives remain readable targets.
        archived_channels: set[str] = set()
        scope_verification_errors: dict[str, str] = {}
        requested_ids = (
            [] if obligation_cursor else
            remaining_channels if remaining_channels is not None else (channels or [])
        )

        async def _verify_archived_target(cid: str):
            async with sem:
                try:
                    data = await _slack_call_with_client(client, "conversations.info", channel=cid)
                    info = data.get("channel", {})
                    if (info.get("id") == cid and info.get("is_archived") is True
                            and (info.get("is_private") is False or info.get("is_member") is True)):
                        archived_channels.add(cid)
                except Exception as exc:
                    scope_verification_errors[cid] = str(exc)

        await asyncio.gather(*(
            _verify_archived_target(cid) for cid in sorted(set(requested_ids) - member_channel_ids)
        ))
        activity_access_ids = member_channel_ids | archived_channels
        if cursor:
            dm_ids = []
        elif queued_obligations:
            dm_ids = sorted({item["channel_id"] for item in queued_obligations["items"] if item["kind"] == "dm"})
        else:
            # users.conversations does not reliably expose unread_count and
            # stars.list can be empty. Inspect all discovered DM/MPIM latest
            # activity, then apply the window and current last-sender check.
            dm_ids = sorted(member_dm_ids | starred_dm_ids | unread_dm_ids)
        # Issue #23: when `until` is set, the caller is asking about a
        # bounded historical window, not "what's unread right now." The
        # default pool (starred ∪ unread) silently drops a channel that
        # was active during [since, until] but is now read — because
        # `stars.list` is effectively dead for many users post-2024,
        # `starred_ch_ids` is usually empty in practice, so the pool
        # collapses to current-unread-only. That breaks the determinism
        # `until` exists to provide.
        #
        # When `until` is set, broaden to **every member channel**.
        # MAX_CHANNELS_TO_SCAN (50 per page) keeps each call bounded;
        # next_cursor preserves remaining members. Without
        # `until` the default pool stays — live morning briefings still
        # surface starred + unread only, which is the correct filter
        # there (no one wants already-handled channels in a briefing).
        if obligation_cursor:
            non_dm_pool = set()
        elif channels is not None:
            non_dm_pool = set(channels) & activity_access_ids
        elif until_unix is not None:
            non_dm_pool: set[str] = {
                cid for cid in member_channel_ids
                if not cid.startswith("D")  # exclude IMs; DMs handled separately
            }
        else:
            non_dm_pool = starred_ch_ids | unread_ch_ids
        non_dm_ids: list[str] = sorted(non_dm_pool)

        # Phase 3a: inspect latest in-window DM activity independently of
        # read/star state, then check current replies beyond the window too.
        dm_active_ids: set[str] = set()
        dm_resolution_pages = 0
        async def _check_dm(ch_id: str) -> dict | None:
            nonlocal dm_resolution_pages
            async with sem:
                try:
                    params = {"channel": ch_id, "limit": "2", "oldest": str(since_unix)}
                    if until_unix is not None:
                        params["latest"] = str(until_unix)
                    data = await _slack_call_with_client(client, "conversations.history", **params)
                    if not isinstance(data.get("messages"), list):
                        raise ValueError("DM history returned no message list")
                    msgs = [m for m in data["messages"] if since_unix <= float(m.get("ts", "0"))
                            and (until_unix is None or float(m.get("ts", "0")) < until_unix)]
                    if not msgs:
                        return None
                    last = max(msgs, key=lambda m: float(m["ts"]))
                except Exception as exc:
                    errors.append({"scope": "dm", "channel_id": ch_id, "reason": str(exc), **_rate_metadata(exc)})
                    return None
                dm_active_ids.add(ch_id)
                last_user = last.get("user", "")
                if last_user == my_user_id or not last_user:
                    return None
                entry = {
                    "channel_id": ch_id, "channel_type": dm_types.get(ch_id, "im"),
                    "_last_user_id": last_user, "last_message": last.get("text", "")[:300],
                    "ts": last["ts"], "ts_iso": _iso_ts(last["ts"]),
                    "resolution_status": "unanswered", **_read_extras(last),
                }
                checks = []
                if until_unix is not None:
                    checks.append(("conversations.history", {"channel": ch_id, "oldest": last["ts"],
                                                           "limit": "100", "inclusive": "true"}))
                if last.get("reply_count") or last.get("thread_ts"):
                    checks.append(("conversations.replies", {"channel": ch_id,
                                                           "ts": str(last.get("thread_ts") or last["ts"]), "limit": "50"}))
                try:
                    for method, base_params in checks:
                        history_cursor = None
                        seen_history_cursors: set[str] = set()
                        for _ in range(100):
                            params = dict(base_params)
                            if history_cursor:
                                params["cursor"] = history_cursor
                            current = await _slack_call_with_client(client, method, **params)
                            if not isinstance(current.get("messages"), list):
                                raise ValueError("DM reply check returned no message list")
                            dm_resolution_pages += 1
                            if any(m.get("user") == my_user_id and float(m.get("ts", "0")) > float(last["ts"])
                                   for m in current["messages"]):
                                return None
                            next_history_cursor = current.get("response_metadata", {}).get("next_cursor") or None
                            if not current.get("has_more") and not next_history_cursor:
                                break
                            if not next_history_cursor or next_history_cursor in seen_history_cursors:
                                raise ValueError("Missing or non-advancing DM reply cursor")
                            seen_history_cursors.add(next_history_cursor)
                            history_cursor = next_history_cursor
                        else:
                            raise ValueError("DM reply page guard exceeded")
                    return entry
                except Exception as exc:
                    errors.append({"scope": "dm", "channel_id": ch_id, "reason": str(exc), **_rate_metadata(exc)})
                    entry["resolution_status"] = "unverified_incomplete"
                    return entry

        dm_results = await asyncio.gather(*(_check_dm(cid) for cid in dm_ids))
        unanswered_dms = [d for d in dm_results if d]
        if include_recent_dms:
            # Reuse global discovery, but retain context even when already
            # answered or outbound-last. Normal channels are not opted in.
            non_dm_pool |= dm_active_ids
            non_dm_ids = sorted(non_dm_pool)

        # Phase 2: collect mention candidates from the 3 search results
        def _candidates_from(search_result: dict | None, trigger: str) -> list[dict]:
            if not search_result:
                return []
            out = []
            for m in search_result.get("messages", {}).get("matches", []):
                ch = m.get("channel", {}) or {}
                cid = ch.get("id")
                ts = m.get("ts")
                if not cid or not ts:
                    continue
                text = _unescape_slack_text(m.get("text", "") or "")
                # to:me also matches plain DM messages. Those belong to the
                # global DM path, not to explicit mention/thread resolution.
                refs = _usergroup_refs(text) & set(own_groups)
                if trigger == "direct" and f"<@{my_user_id}>" not in text:
                    if not refs:
                        continue
                    effective_trigger = "usergroup"
                else:
                    effective_trigger = trigger
                if trigger == "usergroup" and not refs:
                    continue
                # search.messages returns hits from any channel the
                # user can read, including public channels they never
                # joined. Drop those — only surface mentions from
                # channels/DMs the user is currently a member of.
                if cid not in member_channel_ids:
                    continue
                try:
                    if float(ts) < since_unix:
                        continue
                    # Issue #18: drop candidates past the upper bound so
                    # historical replays don't bleed in messages from the
                    # future-from-the-fixture's-perspective.
                    if until_unix is not None and float(ts) >= until_unix:
                        continue
                except ValueError:
                    continue
                out.append({
                    "channel_id": cid,
                    "channel_name": f"#{ch.get('name')}" if ch.get("name") else cid,
                    "ts": ts,
                    "thread_ts": _message_thread_ts(m),
                    "author_id": m.get("user", "") or "",
                    "author_username": m.get("username", "") or "",
                    "text": _unescape_slack_text(m.get("text", "") or ""),
                    "trigger": effective_trigger,
                    **({"usergroup_ids": sorted(refs)} if effective_trigger == "usergroup" else {}),
                })
            return out

        if queued_obligations:
            candidates = []
            for item in queued_obligations["items"]:
                if item["kind"] != "mention":
                    continue
                if item["channel_id"] not in member_channel_ids:
                    errors.append({"scope": "mentions", "channel_id": item["channel_id"],
                                   "ts": item["ts"], "reason": "not_in_membership"})
                    continue
                candidates.append({**item, "channel_name": item["channel_id"],
                                   "author_id": "", "author_username": "",
                                   "text": "[Original message awaiting current source verification]"})
        else:
            candidates = (
                _candidates_from(s_direct, "direct")
                + _candidates_from(s_channel, "channel")
                + _candidates_from(s_here, "here")
                + [c for result in group_search_results.values() for c in _candidates_from(result, "usergroup")]
            )

        # Dedupe by (channel, ts); precedence: direct > channel > here
        precedence = {"direct": 0, "usergroup": 1, "channel": 2, "here": 3}
        by_key: dict[tuple[str, str], dict] = {}
        for c in candidates:
            key = (c["channel_id"], c["ts"])
            existing = by_key.get(key)
            if existing is None or precedence[c["trigger"]] < precedence[existing["trigger"]]:
                by_key[key] = c

        deduped = sorted(by_key.values(), key=lambda c: float(c["ts"]), reverse=True)
        # Bound work per page, never discard the remaining known requests.
        pending_obligations = [
            _mention_cursor_item(c) for c in deduped[MAX_MENTIONS_TO_RESOLVE:]
        ]
        deduped = deduped[:MAX_MENTIONS_TO_RESOLVE]

        participation_seeds: dict[tuple[str, str], dict] = {}
        if queued_obligations:
            own_posts = [item for item in queued_obligations["items"] if item["kind"] == "participation"]
        else:
            own_posts = []
            for post in (s_own or {}).get("messages", {}).get("matches", []):
                if post.get("user") != my_user_id:
                    errors.append({"scope": "participation", "reason": "own_search_author_unverified"})
                    continue
                try:
                    touch = float(post["ts"])
                    cid = (post.get("channel") or {})["id"]
                    root = _message_thread_ts(post)
                    if touch < scan_now - 48 * 3600:
                        continue
                    own_posts.append({"kind": "participation", "channel_id": cid,
                                      "thread_ts": root, "last_participation_ts": post["ts"],
                                      "channel_name": (post.get("channel") or {}).get("name") or cid})
                except (KeyError, ValueError, TypeError) as exc:
                    errors.append({"scope": "participation", "reason": str(exc)})
        for seed in own_posts:
            if float(seed["last_participation_ts"]) < scan_now - 48 * 3600:
                continue
            key = (seed["channel_id"], seed["thread_ts"])
            prior = participation_seeds.get(key)
            if prior is None or float(seed["last_participation_ts"]) > float(prior["last_participation_ts"]):
                participation_seeds[key] = seed
        selected_seeds = sorted(participation_seeds.values(), key=lambda s: float(s["last_participation_ts"]), reverse=True)
        pending_obligations.extend(selected_seeds[MAX_MENTIONS_TO_RESOLVE:])
        selected_seeds = selected_seeds[:MAX_MENTIONS_TO_RESOLVE]

        # Group candidates by (channel, thread_ts) — one replies-call per thread
        thread_groups: dict[tuple[str, str], list[dict]] = {}
        for c in deduped:
            thread_groups.setdefault((c["channel_id"], c["thread_ts"]), []).append(c)

        async def _resolve_thread(ch_id: str, thread_ts: str, scope: str = "mentions") -> tuple[tuple[str, str], _ThreadResolution]:
            messages: list[dict] = []
            reply_cursor = None
            seen_cursors: set[str] = set()
            pages_fetched = 0
            async with sem:
                try:
                    for _ in range(100):
                        params = {"channel": ch_id, "ts": thread_ts, "limit": "50"}
                        if reply_cursor:
                            params["cursor"] = reply_cursor
                        data = await _slack_call_with_client(client, "conversations.replies", **params)
                        if not isinstance(data.get("messages"), list):
                            raise ValueError("Thread read returned no message list")
                        messages.extend(data["messages"])
                        pages_fetched += 1
                        next_reply_cursor = data.get("response_metadata", {}).get("next_cursor") or None
                        if not data.get("has_more") and not next_reply_cursor:
                            break
                        if not next_reply_cursor or next_reply_cursor in seen_cursors:
                            raise ValueError("Missing or non-advancing thread cursor")
                        seen_cursors.add(next_reply_cursor)
                        reply_cursor = next_reply_cursor
                    else:
                        raise ValueError("Thread page guard exceeded")
                except httpx.HTTPStatusError as e:
                    status_code = e.response.status_code
                    if status_code == 429:
                        # Issue #9: rate-limited candidates were silently
                        # dropped from unresolved_mentions, with a raw httpx
                        # string in summary.errors[]. Surface them as
                        # "unverified" so the consumer knows the mention
                        # exists but couldn't be confirmed.
                        retry_after_s = _parse_retry_after(
                            e.response.headers.get("Retry-After")
                        )
                        errors.append({
                            "scope": scope,
                            "channel_id": ch_id,
                            "thread_ts": thread_ts,
                            "error_code": "rate_limited",
                            "retry_after_s": retry_after_s,
                        })
                        return (ch_id, thread_ts), _ThreadResolution(
                            "unverified_rate_limited", messages or None, retry_after_s,
                            complete=False, pages_fetched=pages_fetched,
                        )
                    errors.append({
                        "scope": scope,
                        "channel_id": ch_id,
                        "thread_ts": thread_ts,
                        "error_code": "http_error",
                        "status": status_code,
                    })
                    return (ch_id, thread_ts), _ThreadResolution("unverified_error", messages or None, complete=False, pages_fetched=pages_fetched)
                except (httpx.TimeoutException, httpx.ConnectError):
                    errors.append({
                        "scope": scope,
                        "channel_id": ch_id,
                        "thread_ts": thread_ts,
                        "error_code": "transient",
                    })
                    return (ch_id, thread_ts), _ThreadResolution("unverified_error", messages or None, complete=False, pages_fetched=pages_fetched)
                except Exception as e:
                    errors.append({
                        "scope": scope,
                        "channel_id": ch_id,
                        "thread_ts": thread_ts,
                        "error_code": "exception",
                        "reason": str(e),
                    })
                    return (ch_id, thread_ts), _ThreadResolution("unverified_error", messages or None, complete=False, pages_fetched=pages_fetched)
                return (ch_id, thread_ts), _ThreadResolution("ok", messages, pages_fetched=pages_fetched)

        thread_resolutions = await asyncio.gather(
            *(_resolve_thread(cid, tts) for (cid, tts) in thread_groups.keys())
        )
        thread_results_by_key: dict[tuple[str, str], _ThreadResolution] = dict(thread_resolutions)
        missing_participation = [
            (seed["channel_id"], seed["thread_ts"]) for seed in selected_seeds
            if (seed["channel_id"], seed["thread_ts"]) not in thread_results_by_key
        ]
        participation_resolutions = await asyncio.gather(*(
            _resolve_thread(cid, root, "participation") for cid, root in missing_participation
        ))
        participation_by_key = dict(participation_resolutions)
        for seed in selected_seeds:
            key = (seed["channel_id"], seed["thread_ts"])
            if key in thread_results_by_key:
                participation_by_key[key] = thread_results_by_key[key]
        participated_threads = []
        for seed in selected_seeds:
            key = (seed["channel_id"], seed["thread_ts"])
            res = participation_by_key[key]
            messages = res.messages or []
            touch = max([float(seed["last_participation_ts"])] + [
                float(m["ts"]) for m in messages if m.get("user") == my_user_id and m.get("ts")
            ])
            if touch < scan_now - 48 * 3600:
                continue
            updates = [m for m in messages if m.get("user") != my_user_id and m.get("ts")
                       and float(m["ts"]) > touch and since_unix <= float(m["ts"])
                       and (until_unix is None or float(m["ts"]) < until_unix)]
            complete = res.status == "ok" and res.complete
            if not updates and complete:
                continue
            participated_threads.append({
                "channel_id": key[0], "channel_name": seed.get("channel_name", key[0]),
                "thread_ts": key[1], "last_participation_ts": str(touch),
                "last_update_ts": max((m["ts"] for m in updates), key=float, default=None),
                "signal_type": "participated_thread_update",
                "verification_status": "verified" if complete else "unverified_incomplete",
                "_updates": updates, "_thread_messages": messages,
            })

        unresolved_mentions = []
        for (ch_id, thread_ts), group in thread_groups.items():
            res = thread_results_by_key[(ch_id, thread_ts)]
            resolution_complete = res.status == "ok" and res.complete
            thread_msgs = res.messages or []
            by_ts = {tm.get("ts", ""): tm for tm in thread_msgs}
            for candidate in group:
                resolution_complete = res.status == "ok" and res.complete
                c = dict(candidate)
                matched = by_ts.get(c["ts"])
                if matched:
                    c["text"] = _unescape_slack_text(matched.get("text", "") or "")
                    c["author_id"] = matched.get("user", "")
                    if c["author_id"] == my_user_id:
                        continue
                    if c["trigger"] == "usergroup":
                        present = _usergroup_refs(c["text"]) & set(c["usergroup_ids"])
                        if not present:
                            continue
                        if not group_membership_complete or not present & set(own_groups):
                            resolution_complete = False
                            errors.append({"scope": "mentions", "channel_id": ch_id,
                                           "ts": c["ts"], "reason": "usergroup_membership_unverified_or_changed"})
                    else:
                        token = {"direct": f"<@{my_user_id}>", "channel": "<!channel>", "here": "<!here>"}[c["trigger"]]
                        if token not in c["text"]:
                            continue
                    request_ts = max(float(c["ts"]), float((matched.get("edited") or {}).get("ts", c["ts"])))
                    later_reply = any(
                        tm.get("user") == my_user_id and float(tm.get("ts", "0")) > request_ts
                        for tm in thread_msgs
                    )
                    request_reaction = any(
                        reaction.get("name") in _NAMED_REACTIONS and my_user_id in reaction.get("users", [])
                        for reaction in matched.get("reactions", [])
                    )
                    if later_reply or request_reaction:
                        continue
                elif resolution_complete:
                    continue
                resolution_status = "unresolved" if resolution_complete else (
                    "unverified_rate_limited" if res.status == "unverified_rate_limited" else "unverified_incomplete"
                )
                unresolved_mentions.append({
                    "channel_id": c["channel_id"], "channel_name": c["channel_name"],
                    "_author_id": c["author_id"], "author": c["author_username"] or c["author_id"],
                    "text": c["text"], "ts": c["ts"], "ts_iso": _iso_ts(c["ts"]),
                    "thread_ts": c["thread_ts"], "trigger": c["trigger"],
                    "resolution_status": resolution_status,
                    **({"usergroup_ids": c["usergroup_ids"]} if c["trigger"] == "usergroup" else {}),
                    **({"retry_after_s": res.retry_after_s} if res.retry_after_s is not None else {}),
                })

        # Bound output delivery independently of source acquisition, retaining
        # every known DM/request that does not fit on this page.
        all_unanswered_dms = unanswered_dms
        all_unresolved_mentions = unresolved_mentions
        unanswered_dms = all_unanswered_dms[:max_total_clamped]
        capped_mentions = all_unresolved_mentions[:max(0, max_total_clamped - len(unanswered_dms))]
        pending_obligations.extend(
            {"kind": "dm", "channel_id": dm["channel_id"]} for dm in all_unanswered_dms[len(unanswered_dms):]
        )
        pending_obligations.extend(
            _mention_cursor_item(m) for m in all_unresolved_mentions[len(capped_mentions):]
        )
        all_participated_threads = participated_threads
        participation_room = max(0, max_total_clamped - len(unanswered_dms) - len(capped_mentions))
        participated_threads = all_participated_threads[:participation_room]
        pending_obligations.extend({
            "kind": "participation", "channel_id": thread["channel_id"],
            "thread_ts": thread["thread_ts"], "last_participation_ts": thread["last_participation_ts"],
            "channel_name": thread["channel_name"],
        } for thread in all_participated_threads[len(participated_threads):])
        budget_remaining_for_channels = max(0, participation_room - len(participated_threads))

        # Rank mention-channels first, then starred, then membership.
        # MAX_CHANNELS_TO_SCAN is a page size; no candidate is discarded.
        # Channels where you were @-mentioned are always candidates,
        # even if not starred or unread — `stars.list` is effectively
        # dead for many users post-2024.
        mention_channel_ids = {
            m["channel_id"] for m in unresolved_mentions
            if m["channel_id"].startswith(("C", "G"))
        }
        candidate_pool = sorted(
            set(non_dm_ids) | mention_channel_ids
        )

        ranked_channels: list[str] = []
        seen_rank: set[str] = set()
        for cid in candidate_pool:
            if cid in mention_channel_ids and cid not in seen_rank:
                ranked_channels.append(cid)
                seen_rank.add(cid)
        for cid in candidate_pool:
            if cid in starred_ch_ids and cid not in seen_rank:
                ranked_channels.append(cid)
                seen_rank.add(cid)
        for cid in candidate_pool:
            if cid not in seen_rank:
                ranked_channels.append(cid)
                seen_rank.add(cid)

        if obligation_cursor:
            ranked_channels = []
        elif remaining_channels is not None:
            ranked_channels = [cid for cid in remaining_channels if cid in activity_access_ids]
            for cid in remaining_channels:
                if cid not in activity_access_ids:
                    errors.append({"scope": "channel", "channel_id": cid,
                                   "reason": scope_verification_errors.get(cid, "not_in_membership")})
        elif channels is not None:
            for cid in sorted(set(channels) - activity_access_ids):
                errors.append({"scope": "channel", "channel_id": cid,
                               "reason": scope_verification_errors.get(cid, "not_in_membership")})
            # Global mentions remain in unresolved_mentions; do not broaden
            # the caller's explicitly curated activity pool.
            ranked_channels = [cid for cid in ranked_channels if cid in non_dm_pool]

        # The limit is a PAGE size, not a silent ceiling on the channel pool.
        # Read quiet channels too, but never charge them to the output budget.
        scan_channels = ranked_channels[:MAX_CHANNELS_TO_SCAN]
        pending_channels = ranked_channels[MAX_CHANNELS_TO_SCAN:]

        # Phase 3d: fetch history for surviving channels
        async def _fetch_channel(ch_id: str) -> tuple[str, dict | None]:
            async with sem:
                try:
                    params: dict = {
                        "channel": ch_id,
                        "oldest": str(since_unix),
                        "limit": str(limit_per_channel_clamped),
                    }
                    if until_unix is not None:
                        params["latest"] = str(until_unix)
                    data = await _slack_call_with_client(
                        client, "conversations.history", **params,
                    )
                except Exception as e:
                    errors.append({"scope": "channel", "channel_id": ch_id, "reason": str(e)})
                    return ch_id, None
                msgs = data.get("messages", [])
                next_cursor = data.get("response_metadata", {}).get("next_cursor") or None
                truncated = bool(data.get("has_more") or next_cursor)
                return ch_id, {
                    "messages": msgs, "truncated": truncated,
                    "next_cursor": f"channel:{next_cursor}" if next_cursor else None,
                }

        async def _channel_name(ch_id: str) -> tuple[str, str, str]:
            async with sem:
                try:
                    info = await _slack_call_with_client(client, "conversations.info", channel=ch_id)
                    ch_info = info.get("channel", {})
                    if ch_info.get("is_im") or dm_types.get(ch_id) == "im":
                        other = ch_info.get("user", "")
                        if other and other in users:
                            return ch_id, f"DM with {users[other]}", "im"
                        return ch_id, f"DM ({ch_id})", "im"
                    name = ch_info.get("name") or ch_id
                    if ch_info.get("is_mpim") or dm_types.get(ch_id) == "mpim":
                        return ch_id, name, "mpim"
                    return ch_id, f"#{name}", "channel"
                except Exception:
                    return ch_id, ch_id, dm_types.get(ch_id, "channel")

        ch_results = await asyncio.gather(*(_fetch_channel(cid) for cid in scan_channels))
        channel_activity = {}
        quiet_channels: list[str] = []
        for ch_id, info in ch_results:
            if not info:
                continue
            if not info["messages"] and not info["truncated"]:
                quiet_channels.append(ch_id)
                continue
            channel_activity[ch_id] = info

        all_user_ids: set[str] = set()
        for d in unanswered_dms:
            uid = d.get("_last_user_id")
            if uid:
                all_user_ids.add(uid)
        for m in unresolved_mentions:
            uid = m.get("_author_id")
            if uid:
                all_user_ids.add(uid)
        for info in channel_activity.values():
            for msg in info["messages"]:
                if msg.get("user"):
                    all_user_ids.add(msg["user"])
                for r in msg.get("reactions", []):
                    all_user_ids.update(r.get("users", []))

        for thread in participated_threads:
            for msg in thread["_thread_messages"]:
                if msg.get("user"):
                    all_user_ids.add(msg["user"])
                for reaction in msg.get("reactions", []):
                    all_user_ids.update(reaction.get("users", []))
        users = await _resolve_user_names(auth, config, all_user_ids, client=client, cache=usr_cache)

        for d in unanswered_dms:
            uid = d.pop("_last_user_id", "")
            d["person"] = users.get(uid, uid)
        for m in unresolved_mentions:
            uid = m.pop("_author_id", "")
            if uid and uid in users:
                m["author"] = users[uid]

        for thread in participated_threads:
            thread["updates"] = _format_messages_json(thread.pop("_updates"), users)
            thread["thread_messages"] = _format_messages_json(thread.pop("_thread_messages"), users)
            thread["channel_type"] = dm_types.get(thread["channel_id"], "channel")

        # Resolve channel display names (depends on `users` for DM display)
        name_results = await asyncio.gather(*(_channel_name(cid) for cid in channel_activity.keys()))
        ch_names = {ch_id: name for ch_id, name, _ in name_results}
        ch_types = {ch_id: ch_type for ch_id, _, ch_type in name_results}

        # Format messages for output
        formatted_activity: dict[str, dict] = {}
        for ch_id, info in channel_activity.items():
            msgs = info["messages"]
            if aggregate_threads:
                rendered = []
                for msg in msgs:
                    base = {
                        "ts": msg.get("ts", ""),
                        "ts_iso": _iso_ts(msg.get("ts", "")),
                        "user_id": msg.get("user", ""),
                        "user_name": users.get(msg.get("user", ""), msg.get("user", "")),
                        "text": _unescape_slack_text(msg.get("text", "")),
                        **_read_extras(msg),
                    }
                    if msg.get("reply_count", 0) > 0:
                        base["thread_summary"] = {
                            "thread_ts": msg.get("thread_ts") or msg.get("ts", ""),
                            "reply_count": msg.get("reply_count", 0),
                            "last_reply_ts": msg.get("latest_reply", ""),
                            "participants": msg.get("reply_users", []),
                        }
                    rendered.append(base)
            else:
                rendered = _format_messages_json(msgs, users)
            formatted_activity[ch_id] = {
                "name": ch_names.get(ch_id, ch_id),
                "channel_type": ch_types.get(ch_id, "channel"),
                "messages": rendered,
                "truncated": info["truncated"],
                "next_cursor": info["next_cursor"],
            }
        # Defer active output overflow rather than dropping it. Continuations
        # skip global obligations and therefore have their full output budget.
        activity_ids = list(formatted_activity)
        pending_channels = activity_ids[budget_remaining_for_channels:] + pending_channels
        channel_activity = {
            cid: formatted_activity[cid] for cid in activity_ids[:budget_remaining_for_channels]
        }

        # Mention/DM output was capped above and its remainder preserved.
        truncated_channels = [
            cid for cid, info in channel_activity.items() if info.get("truncated")
        ]

        channel_errors = [e for e in errors if e["scope"] == "channel"]
        discovery_complete = bool(unreads_data and unreads_data.get("complete"))
        incomplete = previous_pages_incomplete or not discovery_complete or bool(channel_errors) or any(
            info["truncated"] for info in formatted_activity.values()
        ) or (include_recent_dms and any(e["scope"] == "dm" for e in errors))
        next_cursor = _encode_catch_up_cursor(pending_channels, since_unix, until_unix, incomplete)
        search_complete = all(result and result.get("complete", False) for result in
                              (s_direct, s_channel, s_here, s_own, *group_search_results.values()))
        resolutions_complete = all(res.status == "ok" and res.complete for res in
                                   (*thread_results_by_key.values(), *participation_by_key.values()))
        obligation_source_complete = (
            discovery_complete and group_membership_complete and search_complete and resolutions_complete
            and not previous_obligations_incomplete
            and not any(e["scope"] in ("discovery", "dm", "mentions", "participation") for e in errors)
        )
        next_obligation_cursor = _encode_obligation_cursor(
            pending_obligations, since_unix, until_unix, my_user_id,
            not obligation_source_complete, obligation_key,
        )
        obligations_complete = not cursor and not next_obligation_cursor and obligation_source_complete
        channel_coverage_complete = not obligation_cursor and not next_cursor and not incomplete
        items_returned = (
            len(unanswered_dms) + len(capped_mentions) + len(participated_threads) + len(channel_activity)
        )

    referenced_group_ids = set(own_groups)
    for mention in capped_mentions:
        referenced_group_ids.update(_usergroup_refs(mention["text"]))
    for thread in participated_threads:
        for message in thread["thread_messages"]:
            referenced_group_ids.update(_usergroup_refs(message.get("text", "")))
    group_references = [
        {"id": group["id"], "handle": group["handle"], "is_member": group["id"] in own_groups}
        for group in (groups_data or {}).get("usergroups", []) if group["id"] in referenced_group_ids
    ]
    dm_activity = {}
    if include_recent_dms:
        dm_activity = {cid: info for cid, info in channel_activity.items()
                       if info["channel_type"] in ("im", "mpim")}
        channel_activity = {cid: info for cid, info in channel_activity.items()
                            if info["channel_type"] not in ("im", "mpim")}
    payload = {
        "since": str(int(since_unix)),
        "scan_timestamp": int(time.time()),
        "my_user_id": my_user_id,
        "unanswered_dms": unanswered_dms,
        "unresolved_mentions": capped_mentions,
        "participated_threads": participated_threads,
        "owned_usergroups": [{"id": gid, "handle": handle} for gid, handle in sorted(own_groups.items())],
        "usergroup_references": group_references,
        "channel_activity": channel_activity,
        "dm_activity": dm_activity,
        "next_cursor": next_cursor,
        "next_obligation_cursor": next_obligation_cursor,
        "summary": {
            "channels_scanned": len(scan_channels),
            "channels_with_activity": sum(bool(info["messages"]) for info in channel_activity.values()),
            "channel_candidates": len(ranked_channels),
            "quiet_channels": quiet_channels,
            "archived_channels": sorted(archived_channels),
            "deferred_channels": pending_channels,
            "channel_coverage_complete": channel_coverage_complete,
            "obligations_complete": obligations_complete,
            "dms_scanned": len(dm_ids),
            "dms_with_activity": len(dm_active_ids),
            "include_recent_dms": include_recent_dms,
            "dm_activity_returned": len(dm_activity),
            "dm_activity_coverage_complete": include_recent_dms and channel_coverage_complete,
            "dm_resolution_pages": dm_resolution_pages,
            "mention_candidates": len(by_key),
            "mentions_checked": len(deduped),
            "participation_seeds": len(participation_seeds),
            "participation_threads_checked": len(selected_seeds),
            "participation_thread_pages": sum(res.pages_fetched for _, res in participation_resolutions),
            "usergroup_membership_complete": group_membership_complete,
            "usergroup_search_pages": {gid: (result or {}).get("pages_fetched", 0) for gid, result in group_search_results.items()},
            "participation_search_pages": (s_own or {}).get("pages_fetched", 0),
            "participation_cutoff": str(scan_now - 48 * 3600),
            "supported_relevance_paths": ["dm", "mpim", "direct", "usergroup", "channel", "here", "participated_threads"],
            "search_pages": {name: (result or {}).get("pages_fetched", 0) for name, result in
                             (("direct", s_direct), ("channel", s_channel), ("here", s_here))},
            "thread_pages": sum(res.pages_fetched for res in thread_results_by_key.values()),
            "deferred_obligations": len(pending_obligations),
            "obligation_continuation_page": bool(obligation_cursor),
            "previous_obligations_incomplete": previous_obligations_incomplete,
            "membership_snapshot_reused": bool(unreads_data and unreads_data.get("snapshot_reused")),
            "continuation_page": bool(cursor),
            "previous_pages_incomplete": previous_pages_incomplete,
            "items_returned": items_returned,
            "items_capped_at": max_total_clamped,
            "truncated_channels": truncated_channels,
            "errors": errors,
        },
    }

    if format == "json":
        return _wrap_untrusted(_json.dumps(payload, indent=2))
    return _wrap_untrusted(_format_catch_up_markdown(payload, since_unix))


def _format_catch_up_markdown(payload: dict, since_unix: float) -> str:
    """Render a catch-up payload as markdown."""
    parts = [f"## Catch-up since {_format_ts_date(since_unix)}\n"]

    dms = payload.get("unanswered_dms", [])
    parts.append(f"### Unanswered DMs ({len(dms)})")
    if dms:
        for dm in dms:
            parts.append(
                f"- **{dm['person']}**: {dm.get('last_message', '')[:200]} "
                f"`({dm['channel_id']} | ts: {dm['ts']})`"
            )
    else:
        parts.append("_Not checked on this continuation page._" if payload.get("summary", {}).get("continuation_page") else "_No unanswered DMs in the checked pool._")
    parts.append("")

    ms = payload.get("unresolved_mentions", [])
    parts.append(f"### Unresolved Mentions ({len(ms)})")
    if ms:
        for m in ms:
            trigger = m.get("trigger", "direct")
            tag = ("@user-group" if trigger == "usergroup" else "@channel" if trigger == "channel"
                   else "@here" if trigger == "here" else "direct")
            # Issue #9: rate-limited candidates appear in this list with
            # resolution_status='unverified_rate_limited'. Mark them so
            # human readers know the mention exists but couldn't be
            # confirmed as still unresolved.
            extra = ""
            if m.get("resolution_status") == "unverified_rate_limited":
                ra = m.get("retry_after_s")
                extra = f" [rate-limited, retry after {ra}s]" if ra else " [rate-limited]"
            parts.append(
                f"- **{m['author']}** in **{m.get('channel_name','')}** [{tag}]{extra}: "
                f"{m.get('text','')[:300]} `(channel: {m['channel_id']} | ts: {m['ts']})`"
            )
    else:
        parts.append("_Not checked on this continuation page._" if payload.get("summary", {}).get("continuation_page") else "_No pending requests in the checked results._")
    parts.append("")

    threads = payload.get("participated_threads", [])
    parts.append(f"### Participated-thread updates ({len(threads)})")
    for thread in threads:
        parts.append(f"- {thread['channel_name']} / {thread['thread_ts']} "
                     f"[{thread['verification_status']}]: {len(thread['updates'])} in-window updates; "
                     "informational signal, not an automatically assigned task.")
    parts.append("")
    if payload.get("summary", {}).get("include_recent_dms"):
        dm_activity = payload.get("dm_activity", {})
        parts.append(f"### Recent DM Activity ({len(dm_activity)} conversations)")
        parts.append("_In-window context, including handled exchanges; not automatically assigned work._")
        for ch_id, info in dm_activity.items():
            flag = " [truncated]" if info.get("truncated") else ""
            parts.append(f"#### {info.get('name', ch_id)} [{info['channel_type']}]{flag}")
            for msg in info.get("messages", []):
                user = msg.get("user_name") or msg.get("user_id") or "unknown"
                parts.append(f"- **{user}**: {msg.get('text', '')[:300]}")
        parts.append("")
    activity = payload.get("channel_activity", {})
    parts.append(f"### Channel Activity ({len(activity)} channels active)")
    for ch_id, info in activity.items():
        flag = " [truncated]" if info.get("truncated") else ""
        parts.append(f"#### {info.get('name', ch_id)} ({len(info.get('messages', []))} messages){flag}")
        for msg in info.get("messages", []):
            user = msg.get("user_name") or msg.get("user_id") or "unknown"
            text = msg.get("text", "")[:300]
            parts.append(f"- **{user}**: {text}")
        parts.append("")

    summary = payload.get("summary", {})
    parts.append("### Summary")
    parts.append(f"- Channels scanned: {summary.get('channels_scanned', 0)} / "
                 f"with activity: {summary.get('channels_with_activity', 0)}")
    parts.append(f"- Items returned: {summary.get('items_returned', 0)} "
                 f"(capped at {summary.get('items_capped_at', 0)})")
    if summary.get("truncated_channels"):
        parts.append(f"- Truncated channels: {', '.join(summary['truncated_channels'])}")
    if payload.get("next_cursor"):
        parts.append("- More channel activity remains: call slack_catch_up with the same window and "
                     f"cursor={payload['next_cursor']!r}. Continuations return activity only.")
    for cid in summary.get("truncated_channels", []):
        continuation = activity[cid].get("next_cursor")
        parts.append(f"- History incomplete for {cid}: use slack_read source=channel "
                     f"with the same oldest/latest and cursor={continuation!r}.")
    if payload.get("next_obligation_cursor"):
        parts.append("- More global requests remain: call slack_catch_up with the same window and "
                     f"obligation_cursor={payload['next_obligation_cursor']!r}. Follow independently of the channel cursor.")
    if summary.get("obligation_continuation_page"):
        parts.append("- Channel activity was not repeated on this obligation continuation page.")
    elif not summary.get("channel_coverage_complete"):
        parts.append("- Channel coverage is incomplete; empty sections are not an all-clear.")
    if not summary.get("obligations_complete") and not summary.get("continuation_page"):
        parts.append("- Global request coverage is incomplete; no all-clear is claimed.")
    if summary.get("continuation_page"):
        parts.append("- DM/mention checks were not repeated on this continuation page.")
    if summary.get("errors"):
        parts.append(f"- Errors: {len(summary['errors'])}")

    return "\n".join(parts)


async def _slack_sections_impl(
    ctx: Context,
    payload: SlackSectionsPayload,
) -> str:
    """Return the user's Slack sidebar sections (issue #26).

    Fuses two endpoints:
      - ``users.channelSections.list`` for user-created sections and
        the structural placeholder for the Starred section
      - ``stars.list`` for the Starred section's members, called only
        if the placeholder is present

    Both endpoints are paginated. Filters to user-meaningful section
    types (``standard`` + ``stars``); built-ins (`channels`,
    `direct_messages`, `slack_connect`, etc.) are dropped and counted
    in ``meta.dropped``.

    Strict failure semantics: any underlying call failure or schema
    drift raises ``ToolError``. See the spec at
    ``docs/superpowers/specs/2026-06-24-slack-sections-design.md`` for
    the full design rationale.
    """
    auth, config = _get_deps(ctx)

    # ----- 1. Paginate channelSections.list -----
    sections_raw = await _paginate_channel_sections(auth, config)

    # ----- 2. Validate + categorise -----
    standard_or_stars: list[dict] = []
    dropped: list[dict] = []  # accumulated meta.dropped entries

    # Group built-ins by type for counts in meta.dropped.
    builtin_counts: dict[str, int] = {}
    unknown_section_type_counts: dict[str, int] = {}
    seen_stars_section_count = 0

    for section in sections_raw:
        # Schema-drift fail-loud: section must have id + type.
        sid = section.get("channel_section_id")
        stype = section.get("type")
        if sid is None or stype is None:
            raise ToolError(
                "slack_sections: section is missing required field "
                f"(channel_section_id={sid!r}, type={stype!r}); keys={sorted(section.keys())}"
            )

        if stype not in _USER_MEANINGFUL_SECTION_TYPES:
            # Recognised built-in (channels/direct_messages/etc.) OR an
            # unknown future Slack type. Either way: drop, count, label.
            if stype in _KNOWN_BUILTIN_SECTION_TYPES:
                builtin_counts[stype] = builtin_counts.get(stype, 0) + 1
            else:
                unknown_section_type_counts[stype] = (
                    unknown_section_type_counts.get(stype, 0) + 1
                )
            continue

        if stype == "stars":
            seen_stars_section_count += 1
            if seen_stars_section_count > 1:
                # Multiple stars placeholders is a Slack bug. Keep the
                # first; record the duplicates.
                dropped.append({"kind": "duplicate_stars_section", "count": 1})
                continue

        standard_or_stars.append(section)

    # ----- 3. Conditionally call stars.list -----
    stars_section_present = any(s["type"] == "stars" for s in standard_or_stars)
    stars_items: list[dict] = []
    non_conv_stars_count = 0
    malformed_star_count = 0

    if stars_section_present:
        stars_raw = await _paginate_stars(auth, config)
        for item in stars_raw:
            itype = item.get("type")
            ich = item.get("channel")
            if itype is None:
                malformed_star_count += 1
                continue
            if itype not in _STARS_TYPE_TO_CHANNEL_TYPE:
                # `message` / `file` / future non-conversation types
                non_conv_stars_count += 1
                continue
            if not ich:
                malformed_star_count += 1
                continue
            stars_items.append(item)

    # ----- 4. Build the output sections list, in source order -----
    out_sections: list[dict] = []
    for section in standard_or_stars:
        if section["type"] == "stars":
            if not stars_items:
                # Skip empty-stars wrapper entirely (per spec edge case)
                continue
            members = [_normalize_star_member(i) for i in stars_items]
        else:
            # `standard` — members from channel_ids_page
            page = section.get("channel_ids_page") or {}
            ids = page.get("channel_ids") or []
            members = []
            for cid in ids:
                normalised = _normalize_section_member(cid)
                if normalised is None:
                    # Unknown prefix; drop + count
                    prefix = cid[:1] if cid else ""
                    dropped.append({
                        "kind": f"unknown_id_prefix:{prefix}",
                        "count": 1,
                    })
                    continue
                members.append(normalised)

        out_sections.append({
            "id": section["channel_section_id"],
            "name": _resolve_section_name(section),
            "section_type": section["type"],
            "members": members,
        })

    # ----- 5. Apply name_filter (case-insensitive, whitespace-stripped) -----
    if payload.name_filter is not None:
        needle = payload.name_filter.strip().casefold()
        out_sections = [
            s for s in out_sections
            if s["name"].strip().casefold() == needle
        ]

    # ----- 6. Assemble meta.dropped -----
    if stars_section_present:
        dropped.append({
            "kind": "non_conversation_stars",
            "count": non_conv_stars_count,
        })
    if malformed_star_count > 0:
        dropped.append({
            "kind": "malformed_star_item",
            "count": malformed_star_count,
        })
    for builtin_type, count in builtin_counts.items():
        dropped.append({
            "kind": f"builtin_section:{builtin_type}",
            "count": count,
        })
    for unk_type, count in unknown_section_type_counts.items():
        dropped.append({
            "kind": f"unknown_section_type:{unk_type}",
            "count": count,
        })

    return _wrap_untrusted(_json.dumps({
        "type": "sections",
        "sections": out_sections,
        "meta": {"dropped": dropped},
    }, indent=2))


# ----- internal helpers (private to _slack_sections_impl) -----


async def _paginate_channel_sections(auth, config) -> list[dict]:
    """Loop on cursor until exhausted; accumulate section list.

    Slack returns `cursor` and/or `response_metadata.next_cursor`; both
    are checked. Bounded by ``_SECTIONS_MAX_PAGES`` (runaway guard).

    Slack's ``users.channelSections.list`` returns a non-advancing
    cursor on workspaces that fit in a single page (the cursor is a
    stable token, not a "more data" signal). The probe captured during
    brainstorming showed exactly this. Without explicit detection the
    loop would re-fetch the same page until ``_SECTIONS_MAX_PAGES``
    runs out, accumulating duplicates. Strategy: after each fetch,
    track which cursors we've already requested. If the server returns
    a cursor we've already sent (or the same one we just sent), it has
    no more data; break and DON'T accumulate the page (it's a duplicate
    of the prior fetch).
    """
    out: list[dict] = []
    requested_cursors: set[str] = set()
    cursor: str | None = None
    for _ in range(_SECTIONS_MAX_PAGES):
        kwargs = {"limit": _SECTIONS_PAGE_LIMIT}
        if cursor:
            kwargs["cursor"] = cursor
            requested_cursors.add(cursor)
        data = await _slack_call(
            auth, config, "users.channelSections.list", **kwargs,
        )
        if "channel_sections" not in data:
            raise ToolError(
                "slack_sections: users.channelSections.list response missing "
                f"`channel_sections` key; got keys={sorted(data.keys())}"
            )
        next_cursor = (
            (data.get("response_metadata") or {}).get("next_cursor")
            or data.get("cursor")
        )
        # If the server gave us back a cursor we've already requested,
        # this page is a re-emission of an earlier page — drop it and
        # break. Otherwise accumulate.
        if next_cursor and next_cursor in requested_cursors:
            break
        out.extend(data["channel_sections"])
        if not next_cursor:
            break
        cursor = next_cursor
    return out


async def _paginate_stars(auth, config) -> list[dict]:
    """Loop on next_cursor until exhausted; accumulate stars list.

    Same defensive non-advancing-cursor guard as
    ``_paginate_channel_sections``.
    """
    out: list[dict] = []
    requested_cursors: set[str] = set()
    cursor: str | None = None
    for _ in range(_SECTIONS_MAX_PAGES):
        kwargs = {"limit": _SECTIONS_PAGE_LIMIT}
        if cursor:
            kwargs["cursor"] = cursor
            requested_cursors.add(cursor)
        data = await _slack_call(auth, config, "stars.list", **kwargs)
        if "items" not in data:
            raise ToolError(
                "slack_sections: stars.list response missing `items` key; "
                f"got keys={sorted(data.keys())}"
            )
        next_cursor = (data.get("response_metadata") or {}).get("next_cursor")
        if next_cursor and next_cursor in requested_cursors:
            break
        out.extend(data["items"])
        if not next_cursor:
            break
        cursor = next_cursor
    return out


def _normalize_star_member(item: dict) -> dict:
    """Normalize a stars.list item into the response member shape.

    Uses the API's authoritative `type` field (channel/im/group) → the
    3-value enum. `disambiguation_required` is true only for the legacy
    G prefix (group type maps to mpim but a G-prefix could still be a
    private channel in pre-2019 workspaces).
    """
    cid = item["channel"]
    api_type = item["type"]
    channel_type = _STARS_TYPE_TO_CHANNEL_TYPE[api_type]
    return {
        "id": cid,
        "channel_type": channel_type,
        "disambiguation_required": cid.startswith("G"),
    }


def _normalize_section_member(cid: str) -> dict | None:
    """Normalize a channelSections.list member ID using prefix-mapping.

    Returns None for unknown prefixes (caller drops + counts in meta).
    """
    if not cid:
        return None
    prefix = cid[:1]
    if prefix not in _PREFIX_TO_CHANNEL_TYPE:
        return None
    return {
        "id": cid,
        "channel_type": _PREFIX_TO_CHANNEL_TYPE[prefix],
        "disambiguation_required": prefix == "G",
    }


def _resolve_section_name(section: dict) -> str:
    """Preserve Slack-provided name; synthesise canonical built-in label
    only when Slack returned an empty string. Survives localisation and
    user-customised names.
    """
    name = (section.get("name") or "").strip()
    if name:
        return name
    return _BUILTIN_SECTION_NAMES.get(section["type"], "")


def register_reads(mcp: FastMCP) -> None:
    """Register all read-side intent tools."""

    # Claude Code persists MCP responses over a default char threshold to disk
    # and replaces them with a file reference before the LLM sees them. That
    # silently under-reports whenever an aggregating read returns a busy-day
    # payload. Every read tool that composes multiple items (multi-channel
    # reads, search results, saved items, catch-up) declares the docs-stated
    # hard ceiling so oversized-but-legitimate responses reach the client
    # intact. See issue #31 and
    # https://code.claude.com/docs/en/mcp#raise-the-limit-for-a-specific-tool.
    MAX_RESULT_SIZE_CHARS = 500_000

    @mcp.tool(
        annotations={"readOnlyHint": True, "openWorldHint": True},
        meta={
            "anthropic/alwaysLoad": True,
            "anthropic/searchHint": "read messages from a Slack channel, multiple channels, a thread, or a permalink",
            "anthropic/maxResultSizeChars": MAX_RESULT_SIZE_CHARS,
        },
    )
    async def slack_read(
        ctx: Context,
        payload: Annotated[
            SlackReadPayload,
            "Read messages. Pick source: 'channel', 'channels', 'thread', or 'link'; "
            "each variant's fields are self-describing.",
        ],
    ) -> str:
        """Read messages from a single channel, multiple channels, a thread, or a permalink."""
        return await _slack_read_impl(ctx, payload)

    @mcp.tool(
        annotations={"readOnlyHint": True, "openWorldHint": True},
        meta={
            "anthropic/alwaysLoad": True,
            "anthropic/searchHint": "search Slack messages and files by query",
            "anthropic/maxResultSizeChars": MAX_RESULT_SIZE_CHARS,
        },
    )
    async def slack_search(
        ctx: Context,
        query: Annotated[str, "Search query. Supports Slack operators like in:#channel and from:username — bare username only; from:@Name, from:me and from:<@U…> silently return nothing (Slack operator limitation)."],
        count: Annotated[int, "Number of results to return (1-100)"] = 20,
        sort: Annotated[str, "Sort by: 'timestamp' (newest first) or 'score' (most relevant)"] = "timestamp",
        search_type: Annotated[str, "What to search: 'messages', 'files', or 'both'"] = "messages",
    ) -> str:
        """Search Slack messages and files by query."""
        return await _slack_search_impl(ctx, query, count, sort, search_type)

    @mcp.tool(
        annotations={"readOnlyHint": True, "openWorldHint": True},
        meta={"anthropic/maxResultSizeChars": MAX_RESULT_SIZE_CHARS},
    )
    async def slack_saved(
        ctx: Context,
        limit: Annotated[int, Field(ge=1, le=50), "Number of saved items to return (1-50)"] = 20,
    ) -> str:
        """List your 'Save for later' items in Slack (covers reminders via due dates)."""
        return await _slack_saved_impl(ctx, limit)

    @mcp.tool(
        annotations={"readOnlyHint": True, "openWorldHint": True},
        meta={
            "anthropic/alwaysLoad": True,
            "anthropic/searchHint": "what did I miss on Slack since X — DMs, mentions, channel activity",
            "anthropic/maxResultSizeChars": MAX_RESULT_SIZE_CHARS,
        },
    )
    async def slack_catch_up(
        ctx: Context,
        payload: Annotated[
            SlackCatchUpPayload,
            "What did I miss since X? Composes DMs, user/group mentions, participated-thread updates and channel activity. "
            "Required: since. Optional: until, channels, include_recent_dms, cursor, obligation_cursor, limit_per_channel, max_total, "
            "aggregate_threads, format. Follow next_cursor and next_obligation_cursor independently "
            "until null; use slack_read for truncated channel histories. Empty partial pages are not an all-clear.",
        ],
    ) -> str:
        """Catch up on Slack: optional all-recent IM/MPIM context, global requests, participating-thread updates and scoped channel activity."""
        return await _slack_catch_up_impl(
            ctx,
            payload.since,
            payload.limit_per_channel,
            payload.max_total,
            payload.aggregate_threads,
            payload.format,
            payload.until,
            payload.channels,
            payload.cursor,
            payload.obligation_cursor,
            payload.include_recent_dms,
        )

    @mcp.tool(
        annotations={"readOnlyHint": True, "openWorldHint": True},
        meta={"anthropic/alwaysLoad": True, "anthropic/searchHint": "list the user's Slack sidebar sections (custom sections + Starred)"},
    )
    async def slack_sections(
        ctx: Context,
        payload: Annotated[
            SlackSectionsPayload,
            "Returns the user's sidebar sections (user-created custom sections + "
            "synthetic Starred from stars.list). Optional `name_filter` does a "
            "case-insensitive full-string match with whitespace stripped. Built-in "
            "Slack section types (channels, direct_messages, etc.) are dropped — "
            "their counts surface in `meta.dropped`. Each member carries a "
            "`disambiguation_required` flag: true for legacy G-prefix IDs that "
            "could be either MPIM or private channel.",
        ],
    ) -> str:
        """List the user's Slack sidebar sections (custom + Starred)."""
        return await _slack_sections_impl(ctx, payload)

    @mcp.tool(annotations={"readOnlyHint": True, "openWorldHint": True})
    async def slack_lookup(
        ctx: Context,
        payload: Annotated[
            SlackLookupPayload,
            "Resolve a person or channel to an ID. "
            "type='user' takes query → returns profile + dm_channel_id. "
            "type='users' takes query + limit → returns list of matches. "
            "type='channel' takes query → returns channel_id + metadata. "
            "type='channels' takes query + limit → returns list of matches.",
        ],
    ) -> str:
        """Resolve a name to a user or channel ID. ID resolution only — no message history."""
        return await _slack_lookup_impl(ctx, payload)
