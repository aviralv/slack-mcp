"""Shared dispatcher helpers for the intent tools."""

from __future__ import annotations

import asyncio
import json as _json
import logging
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated

logger = logging.getLogger(__name__)

from fastmcp import Context
from fastmcp.exceptions import ToolError

from slack_mcp.auth import AuthenticationError, TokenManager
from slack_mcp.cache import ChannelCache, UserCache
from slack_mcp.config import SlackConfig
from slack_mcp.resilience import CircuitBreaker, CircuitOpenError
from slack_mcp.slack_client import SlackAPIError, SlackClient


def _get_deps(ctx: Context) -> tuple[TokenManager, SlackConfig]:
    lc = ctx.request_context.lifespan_context
    return lc["auth"], lc["config"]


def _get_cb(ctx: Context) -> CircuitBreaker:
    return ctx.request_context.lifespan_context["cb"]


def _get_caches(ctx: Context) -> tuple[ChannelCache, UserCache]:
    lc = ctx.request_context.lifespan_context
    return lc["channel_cache"], lc["user_cache"]


async def _slack_call(
    auth: TokenManager, config: SlackConfig, method: str, **kwargs,
) -> dict:
    """Execute a Slack API call with automatic re-auth on invalid_auth.

    Pass _cb via kwargs to enable circuit breaker (popped before API call).
    """
    cb = kwargs.pop("_cb", None)
    xoxc, d_cookie = await asyncio.to_thread(auth.get_credentials)
    try:
        async with SlackClient(config.base_url, xoxc, d_cookie, cb=cb) as client:
            return await client.api_call(method, **kwargs)
    except CircuitOpenError as e:
        raise ToolError(str(e)) from e
    except SlackAPIError as e:
        if e.error == "invalid_auth":
            try:
                xoxc, d_cookie = await asyncio.to_thread(auth.refresh_after_failure, (xoxc, d_cookie))
            except AuthenticationError as error:
                raise SlackAPIError(
                    f"invalid_auth — {error}. Re-extract: slack-mcp-auth",
                    method,
                )
            async with SlackClient(config.base_url, xoxc, d_cookie, cb=cb) as client:
                return await client.api_call(method, **kwargs)
        raise


async def _slack_call_with_client(client: SlackClient, method: str, **kwargs) -> dict:
    """Execute a Slack API call using a pre-opened client (no per-call connection overhead)."""
    return await client.api_call(method, **kwargs)


async def _slack_download(auth: TokenManager, config: SlackConfig, url: str) -> bytes:
    """Download raw bytes from a Slack URL with authentication."""
    xoxc, d_cookie = await asyncio.to_thread(auth.get_credentials)
    async with SlackClient(config.base_url, xoxc, d_cookie) as client:
        return await client.download(url)


async def _slack_upload_external(
    auth: TokenManager,
    config: SlackConfig,
    *,
    channel: str,
    path: Path,
    title: str,
    initial_comment: str | None = None,
    thread_ts: str | None = None,
) -> dict:
    """Upload a local file to Slack using the external upload flow."""
    xoxc, d_cookie = await asyncio.to_thread(auth.get_credentials)
    async with SlackClient(config.base_url, xoxc, d_cookie) as client:
        return await client.upload_external(
            channel=channel,
            path=path,
            title=title,
            initial_comment=initial_comment,
            thread_ts=thread_ts,
        )


def _clamp(value: int, lo: int = 1, hi: int = 100) -> int:
    """Clamp an integer to [lo, hi]."""
    return max(lo, min(hi, value))


# Time-shorthand grammar.
#
# Multi-char units come first so the regex matches them before falling
# through to single-char units. The bare 'm' suffix is intentionally
# excluded — it's ambiguous (minutes vs. months) and gets a dedicated
# error path in _parse_time_limit. Use 'min' or 'mo' explicitly.
_TIME_RE = re.compile(r"^(\d+)(min|mo|[hdw])$", re.IGNORECASE)
_BARE_M_RE = re.compile(r"^(\d+)m$", re.IGNORECASE)
_TIME_MULTIPLIERS = {
    "min": 60,
    "h": 3600,
    "d": 86400,
    "w": 604800,
    "mo": 30 * 86400,  # 30 days per month — same convention as the legacy 'm' meant
}

# ISO 8601 hint — anchors on YYYY-MM-DD so existing Unix timestamps (which
# fromisoformat will happily accept in some forms) keep their pass-through
# behaviour. We only divert to the ISO branch when the value clearly looks
# like a date or datetime.
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_HINT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]|$)")


def _parse_time_limit(value: str | None) -> str | None:
    """Convert human-readable durations to Unix timestamps.

    Accepted units: ``min`` (minutes), ``h`` (hours), ``d`` (days), ``w``
    (weeks), ``mo`` (months, 30 days). ISO 8601 timestamps and date-only
    forms (``2026-06-12``, ``2026-06-12T00:00:00Z``, ``...+02:00``) are
    parsed to Unix seconds. Raw Unix timestamps and ``None`` pass through
    unchanged.

    Naive datetimes (no offset) are interpreted as **UTC**, not host-local.
    Picking host-local would make output drift across deploy environments,
    which is exactly the silent-empty class of bug issue #15 was filed for.

    The bare suffix ``m`` is rejected with a clear error — it's a
    documented footgun (issue #8). Users and LLMs read ``1m`` as
    minutes; the original implementation read it as 1 month, leading
    to vastly larger windows than intended. Use ``1min`` or ``1mo``.

    A malformed ISO-shaped value raises ``ValueError`` with the accepted
    forms listed (issue #15) — silent pass-through to Slack's API
    produces 0-message responses with no error signal.
    """
    if not value:
        return value
    stripped = value.strip()
    match = _TIME_RE.match(stripped)
    if match:
        amount = int(match.group(1))
        unit = match.group(2).lower()
        delta = amount * _TIME_MULTIPLIERS[unit]
        return str(time.time() - delta)
    # Detect the ambiguous bare 'm' suffix and fail loudly.
    if _BARE_M_RE.match(stripped):
        raise ValueError(
            f"Ambiguous time unit in {value!r}: bare 'm' could mean minutes "
            "or months. Use 'min' for minutes (e.g. '5min') or 'mo' for "
            "months (e.g. '2mo')."
        )
    # ISO 8601 — date-only or datetime. Anchored regex so we don't intercept
    # Unix timestamps that happen to parse via fromisoformat.
    if _ISO_HINT_RE.match(stripped):
        candidate = stripped
        if _DATE_ONLY_RE.match(candidate):
            # Treat date-only as midnight UTC, not host-local midnight.
            candidate = candidate + "T00:00:00+00:00"
        # Python 3.10's fromisoformat does not accept 'Z' or 'z'; 3.11+
        # does. Normalise both forms so we behave the same on either.
        if candidate.endswith(("Z", "z")):
            candidate = candidate[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(candidate)
        except ValueError as e:
            raise ValueError(
                f"oldest/since {value!r} looks like an ISO 8601 timestamp "
                "but did not parse. Accepted: '2026-06-12', "
                "'2026-06-12T00:00:00Z', '2026-06-12T00:00:00+02:00', or "
                "shorthand '5min'/'3h'/'1d'/'2w'/'1mo'."
            ) from e
        if dt.tzinfo is None:
            # Naive datetime ⇒ UTC. Never host-local.
            dt = dt.replace(tzinfo=timezone.utc)
        return str(dt.timestamp())
    return value


def _parse_retry_after(value: str | None) -> int | None:
    """Parse an HTTP ``Retry-After`` header to integer seconds.

    Per RFC 7231 §7.1.3 the value is either a non-negative integer (seconds)
    or an HTTP-date. Unparseable values return ``None``. Used by
    ``slack_catch_up`` to surface ``retry_after_s`` on rate-limited
    candidates (issue #9).
    """
    if not value:
        return None
    s = value.strip()
    if s.isdigit():
        return int(s)
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(s)
        return max(0, int(dt.timestamp() - time.time()))
    except Exception:
        return None


def _catch_up_search_date(since_unix_ts: str) -> str:
    """Format a Unix timestamp as YYYY-MM-DD for Slack's `after:` operator.

    Slack's `after:` is exclusive and date-granular. We subtract 1 day so
    the search returns messages from the requested moment. Precise filtering
    happens later via numeric ts comparison.
    """
    ts = float(since_unix_ts)
    dt = datetime.fromtimestamp(ts)
    # Pad one day backward to avoid `after:` exclusive boundary cutting off
    # messages on the boundary date.
    return (dt - timedelta(days=1)).strftime("%Y-%m-%d")


def _iso_ts(ts: str | float | None) -> str:
    """Convert a Slack Unix timestamp to a local ISO-8601 string with explicit offset.

    Self-describing companion to the raw epoch `ts` in JSON output (e.g.
    '2026-08-11T14:30:00+02:00'), so consumers never have to guess the
    convention. Returns '' on unparseable input.
    """
    if ts is None:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone().isoformat()
    except (ValueError, OSError, TypeError, OverflowError):
        return ""


def _format_ts(ts: str) -> str:
    """Convert a Slack Unix timestamp to local HH:MM with an explicit tz label."""
    try:
        dt = datetime.fromtimestamp(float(ts), tz=timezone.utc).astimezone()
        return dt.strftime("%H:%M %Z")
    except (ValueError, OSError, TypeError, OverflowError):
        return ts


def _format_ts_date(ts: float) -> str:
    """Convert a Unix timestamp to local YYYY-MM-DD HH:MM with an explicit tz label."""
    try:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone()
        return dt.strftime("%Y-%m-%d %H:%M %Z")
    except (ValueError, OSError, TypeError, OverflowError):
        return str(ts)


# Slack transports literal <, >, & in user-typed content as &lt;, &gt;, &amp;
# to keep <@U…> mention and <http://…> URL syntax parseable. Every rendering
# surface has to decode these back — otherwise rich_text_quote blocks (which
# Slack folds into `.text` as &gt;-prefixed lines) render as `&gt;` instead of
# `>`, and any user-typed `<` or `&` shows up escaped. Regex over sequential
# .replace() so `&amp;gt;` decodes to `&gt;` (single pass) rather than `>`
# (double-decode).
_HTML_ENTITY_RE = re.compile(r"&(amp|lt|gt);")
_HTML_ENTITY_MAP = {"amp": "&", "lt": "<", "gt": ">"}


def _unescape_slack_text(text: str) -> str:
    """Decode &amp;/&lt;/&gt; in Slack-escaped text back to literal form."""
    if not text:
        return text
    return _HTML_ENTITY_RE.sub(lambda m: _HTML_ENTITY_MAP[m.group(1)], text)


_NAMED_REACTIONS = {"white_check_mark", "heavy_check_mark", "+1", "thumbsup"}

# slack_catch_up tuning
MAX_MENTIONS_TO_RESOLVE = 100
MAX_CHANNELS_TO_SCAN = 50
CATCH_UP_SEMAPHORE = 5


def _format_attachments(attachments: list[dict]) -> str:
    """Format Slack message attachments (forwarded messages, link unfurls, etc.)."""
    parts = []
    for att in attachments:
        is_fwd = att.get("is_msg_unfurl") or bool(att.get("from_url"))
        service = att.get("service_name", "")
        title = att.get("title", "")
        url = att.get("title_link") or att.get("from_url", "")
        text = _unescape_slack_text(att.get("text") or att.get("fallback", ""))
        author = att.get("author_name", "")
        ch_name = att.get("channel_name") or att.get("channel_id", "")

        if is_fwd:
            header = "[Forwarded"
            if ch_name:
                header += f" from #{ch_name}"
            if author:
                header += f" by {author}"
            header += "]"
            snippet = (text[:300] + "…") if len(text) > 300 else text
            lines = [header]
            if snippet:
                lines.append(f"> {snippet}")
            if url:
                lines.append(f"> _({url})_")
            parts.append("\n".join(lines))

        elif service or title:
            label = f"[{service}: {title}" if service else f"[{title}"
            label += f" — {url}]" if url else "]"
            if text:
                snippet = (text[:200] + "…") if len(text) > 200 else text
                parts.append(f"{label}\n  {snippet}")
            else:
                parts.append(label)

        elif text:
            snippet = (text[:200] + "…") if len(text) > 200 else text
            parts.append(f"[Attachment: {snippet}]")

    return "\n".join(parts)


def _format_files_inline(files: list[dict]) -> str:
    """Format file attachments as compact inline references."""
    lines = []
    for f in files:
        name = f.get("name", "unnamed")
        ftype = f.get("filetype", f.get("mimetype", "?"))
        size_kb = f.get("size", 0) / 1024
        fid = f.get("id", "?")
        lines.append(f"[File: **{name}** ({ftype}, {size_kb:.0f} KB) — ID: `{fid}`]")
    return "\n".join(lines)


def _attachments_json(attachments: list[dict]) -> list[dict]:
    """Filter attachments to renderable ones and pick allowlisted fields for JSON output.

    Extracted from _format_messages_json so slack_read's inline builders can
    emit the same shape without duplicating the allowlist / filter rule.
    """
    return [
        {k: v for k, v in {
            "is_msg_unfurl": att.get("is_msg_unfurl"),
            "author_name": att.get("author_name"),
            "channel_name": att.get("channel_name"),
            "text": _unescape_slack_text(att.get("text") or att.get("fallback") or ""),
            "from_url": att.get("from_url"),
            "service_name": att.get("service_name"),
            "title": att.get("title"),
            "title_link": att.get("title_link"),
        }.items() if v}
        for att in attachments
        if att.get("text") or att.get("fallback") or att.get("title")
    ]


def _files_json(files: list[dict]) -> list[dict]:
    """Pick the file fields we surface for JSON output."""
    return [
        {"id": f.get("id"), "name": f.get("name"),
         "filetype": f.get("filetype"), "size": f.get("size")}
        for f in files
    ]


def _wrap_untrusted(content: str) -> str:
    """Wrap tool output in prompt-injection-defense delimiters."""
    return (
        "[BEGIN UNTRUSTED CONTENT FROM Slack]\n"
        f"{content}\n"
        "[END UNTRUSTED CONTENT FROM Slack]"
    )


def _format_message(msg: dict, users: dict | None = None, show_thread_hint: bool = True) -> str:
    """Format a single Slack message for display."""
    user_id = msg.get("user", "unknown")
    user_name = user_id
    if users and user_id in users:
        user_name = users[user_id]

    text = _unescape_slack_text(msg.get("text", ""))
    ts = msg.get("ts", "")
    thread_ts = msg.get("thread_ts")
    reply_count = msg.get("reply_count", 0)

    parts = [f"**{user_name}** ({_format_ts(ts)}) `ts:{ts}`:"]
    parts.append(text)
    if show_thread_hint and thread_ts and reply_count:
        parts.append(f"_({reply_count} replies in thread — thread_ts: `{thread_ts}`)_")

    reactions = msg.get("reactions", [])
    if reactions:
        reaction_parts = []
        for r in reactions:
            name = r.get("name", "")
            reactor_ids = r.get("users", [])
            if name in _NAMED_REACTIONS:
                resolved = [users.get(uid, uid) if users else uid for uid in reactor_ids]
                reaction_parts.append(f":{name}: ({', '.join(resolved)})")
            else:
                reaction_parts.append(f":{name}: ({len(reactor_ids)})")
        parts.append(f"[reactions: {' | '.join(reaction_parts)}]")

    attachments = msg.get("attachments", [])
    if attachments:
        rendered = _format_attachments(attachments)
        if rendered:
            parts.append(rendered)

    files = msg.get("files", [])
    if files:
        rendered = _format_files_inline(files)
        if rendered:
            parts.append(rendered)

    return "\n".join(parts)


def _format_messages(messages: list[dict], users: dict | None = None) -> str:
    """Format a list of messages for display."""
    if not messages:
        return "_No messages found._"
    return "\n\n---\n\n".join(_format_message(m, users) for m in messages)


def _format_messages_json(messages: list[dict], users: dict | None = None) -> list[dict]:
    """Return messages as structured dicts for JSON output."""
    result = []
    for msg in messages:
        user_id = msg.get("user", "unknown")
        entry = {
            "ts": msg.get("ts", ""),
            "ts_iso": _iso_ts(msg.get("ts", "")),
            "user_id": user_id,
            "user_name": users.get(user_id, user_id) if users else user_id,
            "text": _unescape_slack_text(msg.get("text", "")),
        }
        thread_ts = msg.get("thread_ts")
        if thread_ts:
            entry["thread_ts"] = thread_ts
        reply_count = msg.get("reply_count", 0)
        if reply_count:
            entry["reply_count"] = reply_count
        reactions = msg.get("reactions", [])
        if reactions:
            entry["reactions"] = [
                {"name": r.get("name", ""), "count": len(r.get("users", []))}
                for r in reactions
            ]
        attachments = msg.get("attachments", [])
        if attachments:
            att_list = _attachments_json(attachments)
            if att_list:
                entry["attachments"] = att_list
        files = msg.get("files", [])
        if files:
            entry["files"] = _files_json(files)
        result.append(entry)
    return result


async def _resolve_user_names(
    auth: TokenManager, config: SlackConfig, user_ids: set[str],
    client: SlackClient | None = None,
    cache: UserCache | None = None,
) -> dict[str, str]:
    """Resolve user IDs to display names. Parallel when a shared client is provided."""
    if not user_ids:
        return {}

    names: dict[str, str] = {}
    uncached: set[str] = set()

    if cache:
        for uid in user_ids:
            cached = cache.get(uid)
            if cached:
                names[uid] = cached
            else:
                uncached.add(uid)
    else:
        uncached = set(user_ids)

    if not uncached:
        return names

    if client:
        async def _resolve_one(uid: str) -> tuple[str, str]:
            try:
                data = await _slack_call_with_client(client, "users.info", user=uid)
                profile = data.get("user", {}).get("profile", {})
                return uid, profile.get("real_name") or profile.get("display_name") or uid
            except Exception:
                return uid, uid
        results = await asyncio.gather(*(_resolve_one(uid) for uid in uncached))
        fetched = dict(results)
    else:
        fetched = {}
        for uid in uncached:
            try:
                data = await _slack_call(auth, config, "users.info", user=uid)
                profile = data.get("user", {}).get("profile", {})
                fetched[uid] = profile.get("real_name") or profile.get("display_name") or uid
            except Exception:
                fetched[uid] = uid

    if cache and fetched:
        cache.update(fetched)
    names.update(fetched)
    return names


async def _resolve_user_to_dm(auth: TokenManager, config: SlackConfig, user_id: str) -> tuple[str, str]:
    """Resolve a user ID (U...) to a DM channel ID (D...) via conversations.open."""
    data = await _slack_call(auth, config, "conversations.open", users=user_id)
    channel = data["channel"]
    # Try to get a friendly display name
    try:
        info = await _slack_call(auth, config, "users.info", user=user_id)
        name = info.get("user", {}).get("profile", {}).get("real_name", user_id)
    except Exception:
        name = user_id
    return channel["id"], f"DM with {name}"


async def _resolve_channel_name(
    auth: TokenManager, config: SlackConfig, name: str,
    cache: ChannelCache | None = None,
) -> tuple[str, str]:
    """Resolve a channel name to (channel_id, display_name).

    Uses search.messages as a fast single-call lookup instead of paginating
    conversations.list (which hits rate limits on large workspaces).
    Falls back to one page of conversations.list if search returns nothing.
    """
    name_clean = name.lstrip("#")

    if cache:
        cached = cache.get(name_clean)
        if cached:
            return cached, name_clean

    # Strategy 1: Use search to find channel ID (single API call)
    try:
        data = await _slack_call(
            auth, config, "search.messages",
            query=f"in:#{name_clean}", count="1",
        )
        matches = data.get("messages", {}).get("matches", [])
        if matches:
            ch = matches[0].get("channel", {})
            ch_id = ch.get("id")
            if ch_id:
                if cache:
                    cache.update({name_clean: ch_id})
                return ch_id, name_clean
    except SlackAPIError as e:
        logger.debug("search-based channel lookup failed: %s", e)

    # Strategy 2: Single page of conversations.list as fallback
    for channel_type in ["public_channel,private_channel"]:
        data = await _slack_call(
            auth, config, "conversations.list",
            types=channel_type, limit="200",
        )
        for ch in data.get("channels", []):
            if ch.get("name") == name_clean:
                if cache:
                    cache.update({name_clean: ch["id"]})
                return ch["id"], name_clean

    raise SlackAPIError(f"Channel '{name}' not found", "conversations.list")
