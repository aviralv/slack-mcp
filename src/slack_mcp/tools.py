"""MCP tool definitions for Slack."""

import asyncio
import json as _json
import logging
import re
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated

logger = logging.getLogger(__name__)

from fastmcp import Context
from fastmcp.exceptions import ToolError

from slack_mcp.auth import AuthenticationError, TokenManager
from slack_mcp.cache import ChannelCache, UserCache
from slack_mcp.config import SlackConfig
from slack_mcp.observability import track_tool_call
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
    xoxc, d_cookie = auth.get_credentials()
    try:
        async with SlackClient(config.base_url, xoxc, d_cookie, cb=cb) as client:
            return await client.api_call(method, **kwargs)
    except CircuitOpenError as e:
        raise ToolError(str(e)) from e
    except SlackAPIError as e:
        if e.error == "invalid_auth":
            try:
                auth.invalidate()
                auth.refresh_from_firefox()
            except AuthenticationError:
                raise SlackAPIError(
                    "invalid_auth — token expired. Re-extract: slack-mcp-auth",
                    method,
                )
            xoxc, d_cookie = auth.get_credentials()
            async with SlackClient(config.base_url, xoxc, d_cookie, cb=cb) as client:
                return await client.api_call(method, **kwargs)
        raise


async def _slack_call_with_client(client: SlackClient, method: str, **kwargs) -> dict:
    """Execute a Slack API call using a pre-opened client (no per-call connection overhead)."""
    return await client.api_call(method, **kwargs)


async def _slack_download(auth: TokenManager, config: SlackConfig, url: str) -> bytes:
    """Download raw bytes from a Slack URL with authentication."""
    xoxc, d_cookie = auth.get_credentials()
    async with SlackClient(config.base_url, xoxc, d_cookie) as client:
        return await client.download(url)


def _clamp(value: int, lo: int = 1, hi: int = 100) -> int:
    """Clamp an integer to [lo, hi]."""
    return max(lo, min(hi, value))


_TIME_RE = re.compile(r"^(\d+)([hdwm])$", re.IGNORECASE)
_TIME_MULTIPLIERS = {"h": 3600, "d": 86400, "w": 604800, "m": 2592000}


def _parse_time_limit(value: str | None) -> str | None:
    """Convert human-readable durations (1d, 2w, 3h, 1m) to Unix timestamps.

    Raw Unix timestamps and None pass through unchanged.
    """
    if not value:
        return value
    match = _TIME_RE.match(value.strip())
    if match:
        amount = int(match.group(1))
        unit = match.group(2).lower()
        delta = amount * _TIME_MULTIPLIERS[unit]
        return str(time.time() - delta)
    return value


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


def _format_ts(ts: str) -> str:
    """Convert a Slack Unix timestamp to local HH:MM."""
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%H:%M")
    except (ValueError, OSError):
        return ts


def _format_ts_date(ts: float) -> str:
    """Convert a Unix timestamp to local YYYY-MM-DD HH:MM."""
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except (ValueError, OSError):
        return str(ts)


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
        text = att.get("text") or att.get("fallback", "")
        author = att.get("author_name", "")
        ch_name = att.get("channel_name") or att.get("channel_id", "")

        if is_fwd:
            header = "[Forwarded"
            if ch_name:
                header += f" from #{ch_name}"
            if author:
                header += f" by {author}"
            header += "]"
            snippet = (text[:300] + "\u2026") if len(text) > 300 else text
            lines = [header]
            if snippet:
                lines.append(f"> {snippet}")
            if url:
                lines.append(f"> _({url})_")
            parts.append("\n".join(lines))

        elif service or title:
            label = f"[{service}: {title}" if service else f"[{title}"
            label += f" \u2014 {url}]" if url else "]"
            if text:
                snippet = (text[:200] + "\u2026") if len(text) > 200 else text
                parts.append(f"{label}\n  {snippet}")
            else:
                parts.append(label)

        elif text:
            snippet = (text[:200] + "\u2026") if len(text) > 200 else text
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
        lines.append(f"[File: **{name}** ({ftype}, {size_kb:.0f} KB) \u2014 ID: `{fid}`]")
    return "\n".join(lines)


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

    text = msg.get("text", "")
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
            "user_id": user_id,
            "user_name": users.get(user_id, user_id) if users else user_id,
            "text": msg.get("text", ""),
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
            att_list = [
                {k: v for k, v in {
                    "is_msg_unfurl": att.get("is_msg_unfurl"),
                    "author_name": att.get("author_name"),
                    "channel_name": att.get("channel_name"),
                    "text": att.get("text") or att.get("fallback"),
                    "from_url": att.get("from_url"),
                    "service_name": att.get("service_name"),
                    "title": att.get("title"),
                    "title_link": att.get("title_link"),
                }.items() if v}
                for att in attachments
                if att.get("text") or att.get("fallback") or att.get("title")
            ]
            if att_list:
                entry["attachments"] = att_list
        files = msg.get("files", [])
        if files:
            entry["files"] = [
                {"id": f.get("id"), "name": f.get("name"),
                 "filetype": f.get("filetype"), "size": f.get("size")}
                for f in files
            ]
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


def register_tools(mcp, config: SlackConfig | None = None):
    """Register all Slack tools on the FastMCP instance."""

    _enabled: set[str] | None = None
    if config and config.enabled_tools:
        _enabled = {t.strip() for t in config.enabled_tools.split(",") if t.strip()}

    def _tool(name: str, **kwargs):
        """Return @mcp.tool(...) or a no-op decorator based on ENABLED_TOOLS."""
        if _enabled is not None and name not in _enabled:
            def _skip(fn):
                return fn
            return _skip
        return mcp.tool(**kwargs)

    @_tool("slack_search",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        meta={"anthropic/alwaysLoad": True, "anthropic/searchHint": "search Slack messages and files by query"},
    )
    async def slack_search(
        ctx: Context,
        query: Annotated[str, "Search query (supports Slack search syntax like 'from:@user in:#channel')"],
        count: Annotated[int, "Number of results to return (1-100)"] = 20,
        sort: Annotated[str, "Sort by: 'timestamp' (newest first) or 'score' (most relevant)"] = "timestamp",
        search_type: Annotated[str, "What to search: 'messages', 'files', or 'both'"] = "messages",
        format: Annotated[str, "Output format: 'markdown' (default) or 'json'"] = "markdown",
    ) -> str:
        """Search Slack messages and files.

        Supports Slack search syntax: from:@user, in:#channel, before:2024-01-01, has:link, etc.
        """
        async def _run() -> str:
            auth, config = _get_deps(ctx)
            parts = []
            json_messages = []
            json_files = []

            if search_type in ("messages", "both"):
                data = await _slack_call(
                    auth, config, "search.messages",
                    query=query, count=str(_clamp(count)), sort=sort,
                )
                matches = data.get("messages", {}).get("matches", [])
                total = data.get("messages", {}).get("total", 0)
                if format == "json":
                    for m in matches:
                        json_messages.append({
                            "channel_name": m.get("channel", {}).get("name", "unknown"),
                            "user": m.get("username", m.get("user", "unknown")),
                            "text": m.get("text", ""),
                            "ts": m.get("ts", ""),
                            "permalink": m.get("permalink", ""),
                        })
                else:
                    parts.append(f"## Messages ({total} total, showing {len(matches)})\n")
                    for m in matches:
                        channel_name = m.get("channel", {}).get("name", "unknown")
                        user = m.get("username", m.get("user", "unknown"))
                        text = m.get("text", "")
                        ts = m.get("ts", "")
                        permalink = m.get("permalink", "")
                        parts.append(f"**{user}** in #{channel_name} ({_format_ts(ts)}):")
                        parts.append(text)
                        if permalink:
                            parts.append(f"[Link]({permalink})")
                        parts.append("---")

            if search_type in ("files", "both"):
                data = await _slack_call(
                    auth, config, "search.files",
                    query=query, count=str(_clamp(count)),
                )
                matches = data.get("files", {}).get("matches", [])
                total = data.get("files", {}).get("total", 0)
                if format == "json":
                    for f in matches:
                        json_files.append({
                            "name": f.get("name", "unnamed"),
                            "filetype": f.get("filetype", ""),
                            "url": f.get("url_private", ""),
                            "user": f.get("user", "unknown"),
                        })
                else:
                    parts.append(f"## Files ({total} total, showing {len(matches)})\n")
                    for f in matches:
                        name = f.get("name", "unnamed")
                        filetype = f.get("filetype", "")
                        user = f.get("user", "unknown")
                        parts.append(f"- **{name}** ({filetype}) by {user}")

            if format == "json":
                payload = {"messages": json_messages, "files": json_files}
                return _wrap_untrusted(_json.dumps(payload, indent=2))

            return _wrap_untrusted("\n".join(parts)) if parts else "_No results._"

        return await track_tool_call("slack_search", _run())

    @_tool("slack_channel_history",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        meta={"anthropic/alwaysLoad": True, "anthropic/searchHint": "read channel or DM message history"},
    )
    async def slack_channel_history(
        ctx: Context,
        channel: Annotated[str, "Channel ID (C...), DM ID (D...), user ID (U...), or channel name (e.g. 'general')"],
        limit: Annotated[int, "Number of messages to return (1-100)"] = 20,
        oldest: Annotated[str | None, "Only messages after this time. Accepts Unix timestamp or human shorthand: 1d, 2w, 3h, 1m (days, weeks, hours, months)"] = None,
        latest: Annotated[str | None, "Only messages before this time. Accepts Unix timestamp or human shorthand: 1d, 2w, 3h, 1m"] = None,
        format: Annotated[str, "Output format: 'markdown' (default) or 'json' (structured data with ts, user_id, thread_ts)"] = "markdown",
    ) -> str:
        """Read message history from a channel or DM.

        If a channel name is provided instead of an ID, the tool will look it up automatically.
        Returns messages in reverse chronological order (newest first).
        """
        async def _run() -> str:
            auth, config = _get_deps(ctx)
            ch_cache, usr_cache = _get_caches(ctx)

            channel_id = channel
            channel_display = channel
            if channel.startswith("U"):
                channel_id, channel_display = await _resolve_user_to_dm(auth, config, channel)
            elif not channel.startswith(("C", "D", "G")):
                channel_id, channel_display = await _resolve_channel_name(auth, config, channel, cache=ch_cache)

            params = {"channel": channel_id, "limit": str(_clamp(limit))}
            parsed_oldest = _parse_time_limit(oldest)
            parsed_latest = _parse_time_limit(latest)
            if parsed_oldest:
                params["oldest"] = parsed_oldest
            if parsed_latest:
                params["latest"] = parsed_latest

            data = await _slack_call(auth, config, "conversations.history", **params)
            messages = data.get("messages", [])

            user_ids = {m.get("user") for m in messages if m.get("user")}
            users = await _resolve_user_names(auth, config, user_ids, cache=usr_cache)

            if format == "json":
                return _wrap_untrusted(_json.dumps({
                    "channel_id": channel_id,
                    "channel_display": channel_display,
                    "messages": _format_messages_json(messages, users),
                }, indent=2))

            header = f"## #{channel_display} — {len(messages)} messages\n"
            return _wrap_untrusted(header + _format_messages(messages, users))

        return await track_tool_call("slack_channel_history", _run())

    @_tool("slack_send_message",
        annotations={"destructiveHint": True},
        meta={"anthropic/alwaysLoad": True, "anthropic/searchHint": "send message to Slack channel or DM"},
    )
    async def slack_send_message(
        ctx: Context,
        channel: Annotated[str, "Channel ID (C...), DM ID (D...), user ID (U...), or channel name"],
        text: Annotated[str, "Message text (supports Slack markdown)"],
        thread_ts: Annotated[str | None, "Timestamp of parent message to reply in thread"] = None,
    ) -> str:
        """Send a message to a Slack channel or DM.

        If a channel name is provided instead of an ID, the tool will look it up.
        HTML messages support basic formatting: <b>bold</b>, <i>italic</i>, <br> for line breaks.
        """
        async def _run() -> str:
            auth, config = _get_deps(ctx)
            ch_cache, _ = _get_caches(ctx)

            channel_id = channel
            if channel.startswith("U"):
                channel_id, _ = await _resolve_user_to_dm(auth, config, channel)
            elif not channel.startswith(("C", "D", "G")):
                channel_id, _ = await _resolve_channel_name(auth, config, channel, cache=ch_cache)

            params = {"channel": channel_id, "text": text}
            if thread_ts:
                params["thread_ts"] = thread_ts

            data = await _slack_call(auth, config, "chat.postMessage", **params)
            ts = data.get("ts", "")
            return f"Message sent to {channel_id} (ts: {ts})"

        return await track_tool_call("slack_send_message", _run())

    @_tool("slack_update_message",
        annotations={"destructiveHint": True},
        meta={"anthropic/searchHint": "update or edit an existing Slack message"},
    )
    async def slack_update_message(
        ctx: Context,
        channel: Annotated[str, "Channel ID (C...) where the message was posted"],
        ts: Annotated[str, "Timestamp of the message to update (from slack_send_message response)"],
        text: Annotated[str, "New message text (replaces entire message)"],
    ) -> str:
        """Update an existing Slack message.

        Requires the channel ID and message timestamp (ts) from the original post.
        """
        async def _run() -> str:
            auth, config = _get_deps(ctx)

            data = await _slack_call(
                auth, config, "chat.update",
                channel=channel, ts=ts, text=text,
            )
            updated_ts = data.get("ts", "")
            return f"Message updated in {channel} (ts: {updated_ts})"

        return await track_tool_call("slack_update_message", _run())

    @_tool("slack_resolve_link",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        meta={"anthropic/searchHint": "parse Slack permalink URL into message and thread"},
    )
    async def slack_resolve_link(
        ctx: Context,
        url: Annotated[str, "Slack permalink (e.g. https://leanix.slack.com/archives/C0A28Q1BUR1/p1772719559214009)"],
        format: Annotated[str, "Output format: 'markdown' (default) or 'json'"] = "markdown",
    ) -> str:
        """Parse a Slack permalink and return the message and its thread.

        Extracts channel ID and timestamp from the URL, fetches the exact message,
        and if it's part of a thread, fetches the full thread.
        """
        async def _run() -> str:
            auth, config = _get_deps(ctx)
            _, usr_cache = _get_caches(ctx)

            match = re.search(r"archives/([A-Z0-9]+)/p(\d+)", url)
            if not match:
                raise ToolError(f"Could not parse Slack link: {url}")

            channel_id = match.group(1)
            raw_ts = match.group(2)
            ts = raw_ts[:-6] + "." + raw_ts[-6:]

            data = await _slack_call(
                auth, config, "conversations.history",
                channel=channel_id, oldest=ts, latest=ts, inclusive="true", limit="1",
            )
            messages = data.get("messages", [])

            if not messages:
                return f"Message not found at {channel_id}/{ts}"

            msg = messages[0]
            user_ids = {msg.get("user")} if msg.get("user") else set()

            thread_ts = msg.get("thread_ts")
            thread_messages = []
            if thread_ts:
                thread_data = await _slack_call(
                    auth, config, "conversations.replies",
                    channel=channel_id, ts=thread_ts,
                )
                thread_messages = thread_data.get("messages", [])
                user_ids.update(m.get("user") for m in thread_messages if m.get("user"))

            users = await _resolve_user_names(auth, config, user_ids, cache=usr_cache)

            if format == "json":
                user_id = msg.get("user", "unknown")
                payload = {
                    "channel_id": channel_id,
                    "ts": ts,
                    "message": {
                        "user": users.get(user_id, user_id),
                        "text": msg.get("text", ""),
                        "ts": msg.get("ts", ""),
                    },
                    "thread": _format_messages_json(thread_messages, users) if thread_messages and len(thread_messages) > 1 else None,
                }
                return _wrap_untrusted(_json.dumps(payload, indent=2))

            parts = [f"## Message in {channel_id}\n"]
            parts.append(_format_message(msg, users))

            if thread_messages and len(thread_messages) > 1:
                parts.append(f"\n### Thread ({len(thread_messages)} messages)\n")
                parts.append(_format_messages(thread_messages, users))

            return _wrap_untrusted("\n".join(parts))

        return await track_tool_call("slack_resolve_link", _run())

    @_tool("slack_users",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        meta={"anthropic/searchHint": "look up Slack user by name"},
    )
    async def slack_users(
        ctx: Context,
        query: Annotated[str, "Name (or partial name) to search for"],
        format: Annotated[str, "Output format: 'markdown' (default) or 'json'"] = "markdown",
    ) -> str:
        """Look up a Slack user by name.

        Searches starred items first (fast), then existing DMs, then falls back
        to full user list pagination if needed.
        """
        async def _run() -> str:
            auth, config = _get_deps(ctx)
            query_lower = query.lower()

            def _format_user_json(user: dict, dm_channel_id: str | None = None) -> str:
                profile = user.get("profile", {})
                payload = {
                    "user_id": user.get("id"),
                    "real_name": profile.get("real_name"),
                    "display_name": profile.get("display_name"),
                    "title": profile.get("title"),
                    "status": f"{profile.get('status_emoji', '')} {profile.get('status_text', '')}".strip(),
                    "dm_channel_id": dm_channel_id,
                }
                return _wrap_untrusted(_json.dumps(payload, indent=2))

            try:
                stars_data = await _slack_call(auth, config, "stars.list", limit="100")
                for item in stars_data.get("items", []):
                    if item.get("type") == "im":
                        ch = item.get("channel", {})
                        user_id = ch.get("user") if isinstance(ch, dict) else None
                        if user_id:
                            info = await _slack_call(auth, config, "users.info", user=user_id)
                            profile = info.get("user", {}).get("profile", {})
                            name = profile.get("real_name", "")
                            if query_lower in name.lower():
                                dm_id = ch.get("id") if isinstance(ch, dict) else None
                                if format == "json":
                                    return _format_user_json(info.get("user", {}), dm_channel_id=dm_id)
                                return _wrap_untrusted(_format_user(info.get("user", {}), dm_channel_id=dm_id))
            except SlackAPIError as e:
                logger.debug("stars.list lookup failed: %s", e)

            try:
                convos = await _slack_call(
                    auth, config, "conversations.list",
                    types="im", limit="200",
                )
                for ch in convos.get("channels", []):
                    user_id = ch.get("user")
                    if user_id:
                        info = await _slack_call(auth, config, "users.info", user=user_id)
                        profile = info.get("user", {}).get("profile", {})
                        name = profile.get("real_name", "")
                        if query_lower in name.lower():
                            if format == "json":
                                return _format_user_json(info.get("user", {}), dm_channel_id=ch.get("id"))
                            return _wrap_untrusted(_format_user(info.get("user", {}), dm_channel_id=ch.get("id")))
            except SlackAPIError as e:
                logger.debug("conversations.list DM lookup failed: %s", e)

            cursor = None
            while True:
                params = {"limit": "200"}
                if cursor:
                    params["cursor"] = cursor
                data = await _slack_call(auth, config, "users.list", **params)
                for member in data.get("members", []):
                    name = member.get("profile", {}).get("real_name", "")
                    display = member.get("profile", {}).get("display_name", "")
                    if query_lower in name.lower() or query_lower in display.lower():
                        if format == "json":
                            return _format_user_json(member)
                        return _wrap_untrusted(_format_user(member))
                cursor = data.get("response_metadata", {}).get("next_cursor")
                if not cursor:
                    break

            return f"No user found matching '{query}'."

        return await track_tool_call("slack_users", _run())

    @_tool("slack_my_starred",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        meta={"anthropic/searchHint": "list starred channels, DMs, and group chats"},
    )
    async def slack_my_starred(
        ctx: Context,
        limit: Annotated[int, "Number of starred items to return (1-100)"] = 50,
        format: Annotated[str, "Output format: 'markdown' (default) or 'json'"] = "markdown",
    ) -> str:
        """List your starred (saved) items — channels, DMs, group chats, messages.

        Starred items are the best way to find key contacts and channels.
        """
        async def _run() -> str:
            auth, config = _get_deps(ctx)

            data = await _slack_call(auth, config, "stars.list", limit=str(_clamp(limit)))
            items = data.get("items", [])

            if not items:
                return "_No starred items._"

            json_items: list[dict] = []
            parts = [f"## Starred Items ({len(items)})\n"]

            for item in items:
                item_type = item.get("type", "unknown")

                if item_type == "message":
                    msg = item.get("message", {})
                    channel = item.get("channel", "")
                    user = msg.get("user", "unknown")
                    text = msg.get("text", "")[:100]
                    if format == "json":
                        json_items.append({"type": item_type, "channel_id": channel, "name": f"{user}: {text}"})
                    else:
                        parts.append(f"- **Message** in {channel} by {user}: {text}")

                elif item_type == "im":
                    ch = item.get("channel", {})
                    if isinstance(ch, dict):
                        user_id = ch.get("user", "")
                        ch_id = ch.get("id", "")
                        try:
                            info = await _slack_call(auth, config, "users.info", user=user_id)
                            name = info.get("user", {}).get("profile", {}).get("real_name", user_id)
                        except Exception:
                            name = user_id
                        if format == "json":
                            json_items.append({"type": item_type, "channel_id": ch_id, "name": name})
                        else:
                            parts.append(f"- **DM** with {name} (channel: {ch_id})")

                elif item_type == "channel":
                    ch = item.get("channel", {})
                    if isinstance(ch, dict):
                        name = ch.get("name", ch.get("id", ""))
                        ch_id = ch.get("id", "")
                        if format == "json":
                            json_items.append({"type": item_type, "channel_id": ch_id, "name": name})
                        else:
                            parts.append(f"- **Channel** #{name} ({ch_id})")

                elif item_type == "group":
                    ch = item.get("group", {})
                    if isinstance(ch, dict):
                        name = ch.get("name", ch.get("id", ""))
                        ch_id = ch.get("id", "")
                        if format == "json":
                            json_items.append({"type": item_type, "channel_id": ch_id, "name": name})
                        else:
                            parts.append(f"- **Group** {name} ({ch_id})")

                elif item_type == "mpim":
                    ch = item.get("channel", {})
                    if isinstance(ch, dict):
                        name = ch.get("name", ch.get("id", ""))
                        ch_id = ch.get("id", "")
                        if format == "json":
                            json_items.append({"type": item_type, "channel_id": ch_id, "name": name})
                        else:
                            parts.append(f"- **Group DM** {name} ({ch_id})")

                else:
                    if format == "json":
                        json_items.append({"type": item_type, "channel_id": "", "name": str(item)[:80]})
                    else:
                        parts.append(f"- **{item_type}**: {str(item)[:80]}")

            if format == "json":
                return _wrap_untrusted(_json.dumps({"items": json_items}, indent=2))

            return _wrap_untrusted("\n".join(parts))

        return await track_tool_call("slack_my_starred", _run())

    @_tool("slack_thread",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        meta={"anthropic/searchHint": "read thread replies in a Slack channel"},
    )
    async def slack_thread(
        ctx: Context,
        channel: Annotated[str, "Channel ID where the thread lives"],
        thread_ts: Annotated[str, "Timestamp of the parent message (e.g. '1772719559.214009')"],
        limit: Annotated[int, "Max replies to return (1-100)"] = 50,
        format: Annotated[str, "Output format: 'markdown' (default) or 'json'"] = "markdown",
    ) -> str:
        """Read all replies in a Slack thread.

        Provide the channel ID and the parent message's timestamp.
        """
        async def _run() -> str:
            auth, config = _get_deps(ctx)
            _, usr_cache = _get_caches(ctx)

            data = await _slack_call(
                auth, config, "conversations.replies",
                channel=channel, ts=thread_ts, limit=str(_clamp(limit)),
            )
            messages = data.get("messages", [])

            user_ids = {m.get("user") for m in messages if m.get("user")}
            users = await _resolve_user_names(auth, config, user_ids, cache=usr_cache)

            if format == "json":
                payload = {
                    "channel": channel,
                    "thread_ts": thread_ts,
                    "messages": _format_messages_json(messages, users),
                }
                return _wrap_untrusted(_json.dumps(payload, indent=2))

            header = f"## Thread in {channel} ({len(messages)} messages)\n"
            return _wrap_untrusted(header + _format_messages(messages, users))

        return await track_tool_call("slack_thread", _run())

    @_tool("slack_saved",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        meta={"anthropic/searchHint": "list saved-for-later items in Slack"},
    )
    async def slack_saved(
        ctx: Context,
        limit: Annotated[int, "Number of saved items to return (1-100)"] = 20,
        format: Annotated[str, "Output format: 'markdown' (default) or 'json'"] = "markdown",
    ) -> str:
        """List your 'Save for later' items in Slack.

        Returns saved messages with their content, channel, and state.
        These are items you marked with 'Save for later' in the Slack UI.
        """
        async def _run() -> str:
            auth, config = _get_deps(ctx)

            data = await _slack_call(auth, config, "saved.list", limit=str(_clamp(limit)))
            items = data.get("saved_items", [])

            if not items:
                return "_No saved items._"

            parts = [f"## Saved for Later ({len(items)} items)\n"]
            json_items = []

            for item in items:
                channel_id = item.get("item_id", "")
                ts = item.get("ts", "")
                state = item.get("state", "")
                date_due = item.get("date_due", 0)
                date_snoozed = item.get("date_snoozed_until", 0)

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
                                user_name = info.get("user", {}).get("profile", {}).get("real_name", user_id)
                            except Exception:
                                user_name = user_id
                            text = msgs[0].get("text", "")[:200]
                            if format == "json":
                                json_items.append({
                                    "channel_id": channel_id,
                                    "ts": ts,
                                    "state": state,
                                    "user_name": user_name,
                                    "text": text,
                                    "date_due": date_due,
                                })
                            else:
                                due_str = ""
                                if date_due:
                                    due_str = f" | due: {_format_ts_date(date_due)}"
                                if date_snoozed:
                                    due_str += f" | snoozed until: {_format_ts_date(date_snoozed)}"
                                parts.append(f"**{user_name}** in {channel_id} ({state}{due_str}):")
                                parts.append(f"{text}")
                                parts.append("---")
                        else:
                            if format == "json":
                                json_items.append({"channel_id": channel_id, "ts": ts, "state": state, "user_name": None, "text": None, "date_due": date_due})
                            else:
                                parts.append(f"- Saved message in {channel_id} (could not fetch)")
                                parts.append("---")
                    except Exception:
                        if format == "json":
                            json_items.append({"channel_id": channel_id, "ts": ts, "state": state, "user_name": None, "text": None, "date_due": date_due})
                        else:
                            parts.append(f"- Saved message in {channel_id} (ts: {ts})")
                            parts.append("---")
                else:
                    if format == "json":
                        json_items.append({"channel_id": channel_id, "ts": ts, "state": state, "user_name": None, "text": None, "date_due": date_due})
                    else:
                        parts.append(f"- {item.get('item_type', 'unknown')}: {channel_id}")
                        parts.append("---")

            if format == "json":
                return _wrap_untrusted(_json.dumps({"items": json_items}, indent=2))

            return _wrap_untrusted("\n".join(parts))

        return await track_tool_call("slack_saved", _run())

    @_tool("slack_message_files",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        meta={"anthropic/searchHint": "list files attached to a Slack message"},
    )
    async def slack_message_files(
        ctx: Context,
        url: Annotated[str | None, "Slack permalink to a message (e.g. https://leanix.slack.com/archives/C.../p...)"] = None,
        channel: Annotated[str | None, "Channel ID (alternative to URL)"] = None,
        ts: Annotated[str | None, "Message timestamp (alternative to URL)"] = None,
    ) -> str:
        """List files attached to a specific Slack message.

        Provide either a permalink URL, or a channel ID + message timestamp.
        Returns file metadata (name, type, size, ID) for each attachment.
        Use slack_download_file with a file ID to download the actual content.
        """
        async def _run() -> str:
            auth, config = _get_deps(ctx)

            if url:
                match = re.search(r"archives/([A-Z0-9]+)/p(\d+)", url)
                if not match:
                    raise ToolError(f"Could not parse Slack link: {url}")
                channel_id = match.group(1)
                raw_ts = match.group(2)
                msg_ts = raw_ts[:-6] + "." + raw_ts[-6:]
            elif channel and ts:
                channel_id = channel
                msg_ts = ts
            else:
                raise ToolError("Provide either a `url` or both `channel` and `ts`.")

            data = await _slack_call(
                auth, config, "conversations.history",
                channel=channel_id, oldest=msg_ts, latest=msg_ts,
                inclusive="true", limit="1",
            )
            messages = data.get("messages", [])
            if not messages:
                return f"Message not found at {channel_id}/{msg_ts}"

            msg = messages[0]
            files = msg.get("files", [])

            if not files:
                return "No files attached to this message."

            parts = [f"## {len(files)} file(s) attached\n"]
            for f in files:
                size_kb = f.get("size", 0) / 1024
                parts.append(
                    f"- **{f.get('name', 'unnamed')}** ({f.get('filetype', '?')}, {size_kb:.0f} KB)\n"
                    f"  ID: `{f.get('id', '?')}`\n"
                    f"  Mimetype: {f.get('mimetype', 'unknown')}"
                )

            parts.append("\nUse `slack_download_file` with a file ID to download.")
            return _wrap_untrusted("\n".join(parts))

        return await track_tool_call("slack_message_files", _run())

    @_tool("slack_download_file",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        meta={"anthropic/searchHint": "download Slack file attachment to local disk"},
    )
    async def slack_download_file(
        ctx: Context,
        file_id: Annotated[str, "Slack file ID (from slack_message_files output)"],
        save_dir: Annotated[str | None, "Directory to save the file to. Defaults to a temp directory."] = None,
    ) -> str:
        """Download a Slack file attachment to local disk.

        Fetches file metadata via files.info, then downloads the actual file.
        Returns the local file path so you can read it with the Read tool.
        Supports PDFs, images, text files, and any other Slack-hosted file.
        """
        async def _run() -> str:
            auth, config = _get_deps(ctx)

            info = await _slack_call(auth, config, "files.info", file=file_id)
            file_meta = info.get("file", {})

            download_url = file_meta.get("url_private_download") or file_meta.get("url_private")
            if not download_url:
                return f"No download URL available for file {file_id}. It may be an external link or snippet."

            content = await _slack_download(auth, config, download_url)

            raw_filename = file_meta.get("name", f"{file_id}.bin")
            filename = Path(raw_filename).name or f"{file_id}.bin"
            if save_dir:
                dest = Path(save_dir)
            else:
                dest = Path(tempfile.gettempdir()) / "slack-mcp-files"
            dest.mkdir(parents=True, exist_ok=True)
            filepath = (dest / filename).resolve()
            if not str(filepath).startswith(str(dest.resolve())):
                return f"Refusing to write outside target directory: {raw_filename}"
            filepath.write_bytes(content)

            size_kb = len(content) / 1024
            return (
                f"Downloaded **{filename}** ({size_kb:.0f} KB) to:\n"
                f"`{filepath}`\n\n"
                f"- Type: {file_meta.get('mimetype', 'unknown')}\n"
                f"- Title: {file_meta.get('title', filename)}\n"
                f"- Uploaded by: {file_meta.get('user', 'unknown')}"
            )

        return await track_tool_call("slack_download_file", _run())

    @_tool("slack_batch_history",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        meta={"anthropic/alwaysLoad": True, "anthropic/searchHint": "fetch history for multiple channels in parallel"},
    )
    async def slack_batch_history(
        ctx: Context,
        channels: Annotated[str, "JSON array of channel/DM IDs (e.g. '[\"C06JC8DATN3\",\"D07PM8CGMML\"]')"],
        oldest: Annotated[str | None, "Only messages after this time (applies to all channels). Accepts Unix timestamp or human shorthand: 1d, 2w, 3h, 1m (days, weeks, hours, months)"] = None,
        limit_per_channel: Annotated[int, "Max messages per channel (1-100)"] = 15,
        include_threads: Annotated[bool, "If true, fetch and inline thread replies for each threaded message"] = False,
        format: Annotated[str, "Output format: 'markdown' (default) or 'json'"] = "markdown",
    ) -> str:
        """Fetch history for multiple channels/DMs in one call.

        Internally parallelizes Slack API requests through a single HTTP connection.
        Channels with no messages in the time range are omitted from the output.
        Returns a structured markdown response with per-channel sections.

        When include_threads is true, fetches and inlines up to 50 replies for each
        threaded message. This reuses the same connection but increases API calls.
        """
        async def _run() -> str:
            auth, config = _get_deps(ctx)
            _, usr_cache = _get_caches(ctx)

            try:
                channel_ids = _json.loads(channels)
            except _json.JSONDecodeError:
                raise ToolError("`channels` must be a valid JSON array of strings.")
            if not isinstance(channel_ids, list) or not channel_ids:
                raise ToolError("No channels requested.")

            limit = _clamp(limit_per_channel)
            parsed_oldest = _parse_time_limit(oldest)
            sem = asyncio.Semaphore(10)

            xoxc, d_cookie = auth.get_credentials()

            async def _do_batch(xoxc_tok: str, d_cook: str) -> str:
                async with SlackClient(config.base_url, xoxc_tok, d_cook) as client:
                    async def fetch_one(ch_id: str) -> tuple[str, list[dict]]:
                        async with sem:
                            params: dict = {"channel": ch_id, "limit": str(limit)}
                            if parsed_oldest:
                                params["oldest"] = parsed_oldest
                            try:
                                data = await _slack_call_with_client(client, "conversations.history", **params)
                                return ch_id, data.get("messages", [])
                            except Exception as e:
                                logger.debug("batch_history: %s failed: %s", ch_id, e)
                                return ch_id, []

                    async def fetch_thread(ch_id: str, thread_ts: str) -> tuple[tuple[str, str], list[dict]]:
                        async with sem:
                            try:
                                data = await _slack_call_with_client(
                                    client, "conversations.replies",
                                    channel=ch_id, ts=thread_ts, limit="50",
                                )
                                messages = data.get("messages", [])
                                return (ch_id, thread_ts), messages[1:]
                            except Exception as e:
                                logger.debug("batch_history fetch_thread: %s/%s failed: %s", ch_id, thread_ts, e)
                                return (ch_id, thread_ts), []

                    results = await asyncio.gather(*(fetch_one(cid) for cid in channel_ids))
                    channel_messages: dict[str, list[dict]] = {cid: msgs for cid, msgs in results if msgs}

                    thread_replies: dict[tuple[str, str], list[dict]] = {}
                    if include_threads:
                        threaded: list[tuple[str, str]] = []
                        for ch_id, msgs in channel_messages.items():
                            for m in msgs:
                                if m.get("reply_count", 0) > 0:
                                    threaded.append((ch_id, m["ts"]))
                        if threaded:
                            thread_results = await asyncio.gather(
                                *(fetch_thread(ch_id, ts) for ch_id, ts in threaded)
                            )
                            thread_replies = {key: replies for key, replies in thread_results if replies}

                    all_user_ids: set[str] = set()
                    for msgs in channel_messages.values():
                        for m in msgs:
                            if m.get("user"):
                                all_user_ids.add(m["user"])
                            for r in m.get("reactions", []):
                                all_user_ids.update(r.get("users", []))

                    for replies in thread_replies.values():
                        for r in replies:
                            if r.get("user"):
                                all_user_ids.add(r["user"])
                            for rx in r.get("reactions", []):
                                all_user_ids.update(rx.get("users", []))

                    async def resolve_dm_name(ch_id: str) -> tuple[str, str]:
                        async with sem:
                            try:
                                data = await _slack_call_with_client(client, "conversations.info", channel=ch_id)
                                ch_info = data.get("channel", {})
                                if ch_info.get("is_im"):
                                    other_user = ch_info.get("user", "")
                                    if other_user and other_user in users:
                                        return ch_id, f"DM with {users[other_user]}"
                                    elif other_user:
                                        try:
                                            udata = await _slack_call_with_client(client, "users.info", user=other_user)
                                            profile = udata.get("user", {}).get("profile", {})
                                            name = profile.get("real_name") or profile.get("display_name") or other_user
                                            return ch_id, f"DM with {name}"
                                        except Exception:
                                            return ch_id, f"DM ({ch_id})"
                                name = ch_info.get("name") or ch_info.get("name_normalized") or ch_id
                                prefix = "#" if not ch_info.get("is_mpim") else ""
                                return ch_id, f"{prefix}{name}"
                            except Exception:
                                return ch_id, ch_id

                    users = await _resolve_user_names(auth, config, all_user_ids, client=client, cache=usr_cache)

                    name_lookups = [cid for cid in channel_messages]
                    name_results = await asyncio.gather(*(resolve_dm_name(cid) for cid in name_lookups))
                    channel_names: dict[str, str] = dict(name_results)

                    active = len(channel_messages)

                    if format == "json":
                        payload = {
                            "channels": {
                                ch_id: {
                                    "display": channel_names.get(ch_id, ch_id),
                                    "messages": _format_messages_json(msgs, users),
                                }
                                for ch_id, msgs in channel_messages.items()
                            }
                        }
                        return _wrap_untrusted(_json.dumps(payload, indent=2))

                    parts = [f"## Batch History ({len(channel_ids)} channels, {active} with activity)\n"]

                    for ch_id in channel_ids:
                        msgs = channel_messages.get(ch_id)
                        if not msgs:
                            continue
                        display = channel_names.get(ch_id, ch_id)
                        parts.append(f"### {display} ({ch_id}) — {len(msgs)} messages\n")
                        if not include_threads:
                            parts.append(_format_messages(msgs, users))
                        else:
                            for msg in msgs:
                                replies = thread_replies.get((ch_id, msg.get("ts", "")), [])
                                parts.append(_format_message(msg, users, show_thread_hint=not replies))
                                if replies:
                                    parts.append(f"\n> **Thread ({len(replies)} replies):**")
                                    for reply in replies:
                                        indented = _format_message(reply, users).replace("\n", "\n> ")
                                        parts.append(f"> {indented}")
                                parts.append("\n---\n")
                        parts.append("")

                    if not channel_messages:
                        parts.append("_No activity in any channel for the given time range._")

                    return _wrap_untrusted("\n".join(parts))

            try:
                return await _do_batch(xoxc, d_cookie)
            except SlackAPIError as e:
                if e.error == "invalid_auth":
                    try:
                        auth.invalidate()
                        auth.refresh_from_firefox()
                    except AuthenticationError:
                        raise SlackAPIError(
                            "invalid_auth — token expired. Re-extract: slack-mcp-auth",
                            "conversations.history",
                        )
                    xoxc, d_cookie = auth.get_credentials()
                    return await _do_batch(xoxc, d_cookie)
                raise

        return await track_tool_call("slack_batch_history", _run())

    @_tool("slack_mention_status",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        meta={"anthropic/searchHint": "check if @-mentions have been resolved by the user"},
    )
    async def slack_mention_status(
        ctx: Context,
        mentions: Annotated[str, 'JSON array of {channel, ts} objects to check, e.g. \'[{"channel":"C123","ts":"1777301588.288309"}]\''],
        user_id: Annotated[str, "Slack user ID (U...) whose resolution status to check"],
        active_since_ts: Annotated[str | None, "Unix timestamp of user's most recent post anywhere (string) — distinguishes possibly_resolved from unresolved"] = None,
    ) -> str:
        """Check if specific @-mentions have been resolved (replied, reacted, or active elsewhere).

        Takes a batch of mentions and returns per-mention resolution status.
        Uses reply_users, reactions, same-channel history, and cross-channel
        activity signals. DMs are short-circuited via last-message check.
        """
        async def _run() -> str:
            auth, config = _get_deps(ctx)
            cb = _get_cb(ctx)

            try:
                mention_list = _json.loads(mentions)
            except _json.JSONDecodeError:
                raise ToolError("`mentions` must be a valid JSON array.")
            if not isinstance(mention_list, list) or not mention_list:
                raise ToolError("No mentions to check.")
            if not user_id or not user_id.startswith("U"):
                raise ToolError("`user_id` must be a Slack user ID starting with 'U'.")

            try:
                active_ts = float(active_since_ts) if active_since_ts else None
            except ValueError:
                raise ToolError("`active_since_ts` must be a numeric Unix timestamp string.")
            xoxc, d_cookie = auth.get_credentials()
            sem = asyncio.Semaphore(10)

            async def check_one(client, mention: dict) -> dict:
                channel = mention.get("channel", "")
                ts = mention.get("ts", "")
                if not channel or not ts:
                    return {"channel": channel, "ts": ts, "status": "unresolved",
                            "signal": None, "error": "missing channel or ts"}

                base = {"channel": channel, "ts": ts}

                try:
                    if channel.startswith("D"):
                        async with sem:
                            data = await _slack_call_with_client(
                                client, "conversations.history",
                                channel=channel, limit="2",
                            )
                        msgs = data.get("messages", [])
                        if msgs and msgs[0].get("user") == user_id:
                            return {**base, "status": "resolved", "signal": "dm_last_sender"}
                        return {**base, "status": "unresolved", "signal": None}

                    async with sem:
                        thread_data = await _slack_call_with_client(
                            client, "conversations.replies",
                            channel=channel, ts=ts, limit="50",
                        )
                    thread_msgs = thread_data.get("messages", [])

                    if thread_msgs:
                        parent = thread_msgs[0]
                        if user_id in parent.get("reply_users", []):
                            return {**base, "status": "resolved", "signal": "reply_users"}

                        for msg in thread_msgs:
                            for reaction in msg.get("reactions", []):
                                if (reaction.get("name") in _NAMED_REACTIONS
                                        and user_id in reaction.get("users", [])):
                                    return {**base, "status": "resolved", "signal": "reaction"}

                    async with sem:
                        hist_data = await _slack_call_with_client(
                            client, "conversations.history",
                            channel=channel, oldest=ts, limit="20",
                        )
                    for msg in hist_data.get("messages", []):
                        if msg.get("user") == user_id and msg.get("ts") != ts:
                            return {**base, "status": "resolved", "signal": "same_channel_reply"}

                    if active_ts is not None and float(ts) <= active_ts:
                        return {**base, "status": "possibly_resolved",
                                "signal": "cross_channel_activity"}

                    return {**base, "status": "unresolved", "signal": None}

                except SlackAPIError as e:
                    return {**base, "status": "unresolved", "signal": None,
                            "error": str(e)}
                except Exception as e:
                    return {**base, "status": "unresolved", "signal": None,
                            "error": str(e)}

            async with SlackClient(config.base_url, xoxc, d_cookie, cb=cb) as client:
                results = await asyncio.gather(
                    *(check_one(client, m) for m in mention_list)
                )

            return _wrap_untrusted(_json.dumps(list(results), indent=2))

        return await track_tool_call("slack_mention_status", _run())

    @_tool("slack_dm_status",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        meta={"anthropic/searchHint": "check DM reply status — replied or unanswered"},
    )
    async def slack_dm_status(
        ctx: Context,
        channels: Annotated[str, "JSON array of DM channel IDs (D...) to check, e.g. '[\"D07PM8CGMML\"]'"],
    ) -> str:
        """Check reply status for DM channels — whether you replied or they're unanswered.

        Fetches the latest 2 messages per DM and compares the last sender against
        the authenticated user. Returns JSON with per-channel status.

        Use this instead of slack_batch_history when you need to know if a DM
        needs a reply — it fetches without an oldest filter, so it won't miss
        recent replies in high-traffic conversations.
        """
        async def _run() -> str:
            auth, config = _get_deps(ctx)
            cb = _get_cb(ctx)

            try:
                channel_ids = _json.loads(channels)
            except _json.JSONDecodeError:
                raise ToolError("`channels` must be a valid JSON array of strings.")
            if not isinstance(channel_ids, list) or not channel_ids:
                raise ToolError("No channels requested.")

            xoxc, d_cookie = auth.get_credentials()
            sem = asyncio.Semaphore(10)

            async with SlackClient(config.base_url, xoxc, d_cookie, cb=cb) as client:
                auth_data = await _slack_call_with_client(client, "auth.test")
                my_user_id = auth_data["user_id"]

                async def check_one(ch_id: str) -> dict:
                    async with sem:
                        try:
                            data = await _slack_call_with_client(
                                client, "conversations.history",
                                channel=ch_id, limit="2",
                            )
                            msgs = data.get("messages", [])
                            if not msgs:
                                return {"channel_id": ch_id, "status": "empty"}

                            last = msgs[0]
                            last_user = last.get("user", "")
                            last_text = last.get("text", "")[:120]
                            last_ts = last.get("ts", "")

                            user_name = last_user
                            try:
                                info = await _slack_call_with_client(
                                    client, "users.info", user=last_user,
                                )
                                user_name = (
                                    info.get("user", {})
                                    .get("profile", {})
                                    .get("real_name", last_user)
                                )
                            except Exception:
                                pass

                            status = "replied" if last_user == my_user_id else "unanswered"

                            return {
                                "channel_id": ch_id,
                                "status": status,
                                "last_message_from": user_name,
                                "last_message_from_id": last_user,
                                "ts": last_ts,
                                "preview": last_text,
                            }
                        except Exception as e:
                            return {"channel_id": ch_id, "status": "error", "error": str(e)}

                results = await asyncio.gather(*(check_one(cid) for cid in channel_ids))

            return _wrap_untrusted(_json.dumps(list(results), indent=2))

        return await track_tool_call("slack_dm_status", _run())

    @_tool("slack_unreads",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        meta={"anthropic/searchHint": "list channels and DMs with unread messages"},
    )
    async def slack_unreads(
        ctx: Context,
        types: Annotated[str, "Channel types: 'im', 'mpim', 'public_channel', 'private_channel' (comma-separated)"] = "im,mpim",
        limit: Annotated[int, "Max channels to return (1-50)"] = 20,
    ) -> str:
        """List channels with unread messages, prioritized by type (DMs first).

        Calls users.conversations to find channels with unread_count > 0,
        then fetches the latest message per channel. Returns JSON sorted by
        priority: im > mpim > private_channel > public_channel.
        """
        async def _run() -> str:
            auth, config = _get_deps(ctx)
            cb = _get_cb(ctx)

            xoxc, d_cookie = auth.get_credentials()
            sem = asyncio.Semaphore(10)
            type_priority = {"im": 0, "mpim": 1, "private_channel": 2, "public_channel": 3}

            async with SlackClient(config.base_url, xoxc, d_cookie, cb=cb) as client:
                data = await _slack_call_with_client(
                    client, "users.conversations",
                    types=types, exclude_archived="true", limit="200",
                )
                channels = data.get("channels", [])
                unread = [
                    ch for ch in channels
                    if ch.get("unread_count", 0) > 0
                ]

                if not unread:
                    return _wrap_untrusted(_json.dumps({"channels": [], "total_unread": 0}, indent=2))

                unread.sort(key=lambda ch: (
                    type_priority.get(
                        "im" if ch.get("is_im") else
                        "mpim" if ch.get("is_mpim") else
                        "private_channel" if ch.get("is_private") else
                        "public_channel",
                        9,
                    ),
                    -(ch.get("unread_count", 0)),
                ))

                capped = unread[:_clamp(limit, 1, 50)]

                async def fetch_latest(ch: dict) -> dict:
                    ch_id = ch.get("id", "")
                    ch_type = (
                        "im" if ch.get("is_im") else
                        "mpim" if ch.get("is_mpim") else
                        "private_channel" if ch.get("is_private") else
                        "public_channel"
                    )
                    ch_name = ch.get("name", ch_id)
                    unread_count = ch.get("unread_count", 0)

                    entry: dict = {
                        "channel_id": ch_id,
                        "type": ch_type,
                        "name": ch_name,
                        "unread_count": unread_count,
                    }

                    async with sem:
                        try:
                            hist = await _slack_call_with_client(
                                client, "conversations.history",
                                channel=ch_id, limit="1",
                            )
                            msgs = hist.get("messages", [])
                            if msgs:
                                msg = msgs[0]
                                user_id = msg.get("user", "")
                                user_name = user_id
                                try:
                                    info = await _slack_call_with_client(
                                        client, "users.info", user=user_id,
                                    )
                                    user_name = (
                                        info.get("user", {})
                                        .get("profile", {})
                                        .get("real_name", user_id)
                                    )
                                except Exception:
                                    pass
                                entry["latest_message"] = {
                                    "user_id": user_id,
                                    "user_name": user_name,
                                    "text": msg.get("text", "")[:120],
                                    "ts": msg.get("ts", ""),
                                }
                        except Exception as e:
                            entry["error"] = str(e)

                    return entry

                results = await asyncio.gather(*(fetch_latest(ch) for ch in capped))

            total = sum(ch.get("unread_count", 0) for ch in unread)
            payload = {"channels": list(results), "total_unread": total}
            return _wrap_untrusted(_json.dumps(payload, indent=2))

        return await track_tool_call("slack_unreads", _run())

    @_tool("slack_catch_up",
        annotations={"readOnlyHint": True, "openWorldHint": True},
        meta={"anthropic/alwaysLoad": True, "anthropic/searchHint": "what did I miss on Slack since X — DMs, mentions, channel activity"},
    )
    async def slack_catch_up(
        ctx: Context,
        since: Annotated[str, "Time floor — Unix timestamp or shorthand: 1d, 2w, 3h, 1m"],
        limit_per_channel: Annotated[int, "Max messages per channel in activity section (1-100)"] = 15,
        max_total: Annotated[int, "Cap on total items returned across sections (1-500)"] = 50,
        aggregate_threads: Annotated[bool, "If true, thread parents return summary instead of inline replies"] = False,
        format: Annotated[str, "Output format: 'markdown' (default) or 'json'"] = "markdown",
    ) -> str:
        """Catch up on Slack since a given time.

        Returns prioritized sections: unanswered DMs, unresolved @-mentions
        (including @channel and @here), and recent channel activity in starred +
        unread channels. Composes search.messages, conversations.history, and
        thread-resolution into one call.
        """
        async def _run() -> str:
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

            search_date = _catch_up_search_date(parsed_since)
            limit_per_channel_clamped = _clamp(limit_per_channel, 1, 100)
            max_total_clamped = _clamp(max_total, 1, 500)

            xoxc, d_cookie = auth.get_credentials()
            sem = asyncio.Semaphore(CATCH_UP_SEMAPHORE)

            errors: list[dict] = []

            async with SlackClient(config.base_url, xoxc, d_cookie, cb=cb) as client:
                async def _safe(coro, on_error_scope: str, on_error_extra: dict | None = None):
                    try:
                        return await coro
                    except Exception as e:
                        entry = {"scope": on_error_scope, "reason": str(e)}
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
                            all_channels.extend(page.get("channels", []))
                            cursor = page.get("response_metadata", {}).get("next_cursor") or None
                            if not cursor:
                                break
                        return {"channels": all_channels}

                async def _search(query: str):
                    async with sem:
                        return await _slack_call_with_client(
                            client, "search.messages",
                            query=query, count="100", sort="timestamp",
                        )

                auth_data, stars_data, unreads_data, s_direct, s_channel, s_here = await asyncio.gather(
                    _safe(_auth_test(), "discovery", {"step": "auth.test"}),
                    _safe(_stars(), "discovery", {"step": "stars.list"}),
                    _safe(_unreads(), "discovery", {"step": "users.conversations"}),
                    _safe(_search(f"to:me after:{search_date}"), "mentions", {"query": "to:me"}),
                    _safe(_search(f"@channel after:{search_date}"), "mentions", {"query": "@channel"}),
                    _safe(_search(f"@here after:{search_date}"), "mentions", {"query": "@here"}),
                )

                if not auth_data or "user_id" not in auth_data:
                    raise ToolError("auth.test failed — cannot determine current user.")
                my_user_id = auth_data["user_id"]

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
                if unreads_data:
                    for ch in unreads_data.get("channels", []):
                        cid = ch.get("id", "")
                        if not cid:
                            continue
                        member_channel_ids.add(cid)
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

                dm_ids: list[str] = sorted(starred_dm_ids | unread_dm_ids)
                non_dm_ids: list[str] = sorted(starred_ch_ids | unread_ch_ids)

                # Phase 3a: check DMs for last-sender — surface unanswered ones.
                async def _check_dm(ch_id: str) -> dict | None:
                    async with sem:
                        try:
                            data = await _slack_call_with_client(
                                client, "conversations.history",
                                channel=ch_id, limit="2",
                            )
                        except Exception as e:
                            errors.append({"scope": "dm", "channel_id": ch_id, "reason": str(e)})
                            return None
                        msgs = data.get("messages", [])
                        if not msgs:
                            return None
                        last = msgs[0]
                        last_user = last.get("user", "")
                        if last_user == my_user_id or not last_user:
                            return None
                        return {
                            "channel_id": ch_id,
                            "_last_user_id": last_user,
                            "last_message": last.get("text", "")[:300],
                            "ts": last.get("ts", ""),
                        }

                dm_results = await asyncio.gather(*(_check_dm(cid) for cid in dm_ids))
                unanswered_dms = [d for d in dm_results if d]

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
                        # search.messages returns hits from any channel the
                        # user can read, including public channels they never
                        # joined. Drop those — only surface mentions from
                        # channels/DMs the user is currently a member of.
                        if cid not in member_channel_ids:
                            continue
                        try:
                            if float(ts) < since_unix:
                                continue
                        except ValueError:
                            continue
                        out.append({
                            "channel_id": cid,
                            "channel_name": f"#{ch.get('name')}" if ch.get("name") else cid,
                            "ts": ts,
                            "thread_ts": m.get("thread_ts") or ts,
                            "author_id": m.get("user", "") or "",
                            "author_username": m.get("username", "") or "",
                            "text": m.get("text", "") or "",
                            "trigger": trigger,
                        })
                    return out

                candidates = (
                    _candidates_from(s_direct, "direct")
                    + _candidates_from(s_channel, "channel")
                    + _candidates_from(s_here, "here")
                )

                # Dedupe by (channel, ts); precedence: direct > channel > here
                precedence = {"direct": 0, "channel": 1, "here": 2}
                by_key: dict[tuple[str, str], dict] = {}
                for c in candidates:
                    key = (c["channel_id"], c["ts"])
                    existing = by_key.get(key)
                    if existing is None or precedence[c["trigger"]] < precedence[existing["trigger"]]:
                        by_key[key] = c

                deduped = sorted(by_key.values(), key=lambda c: float(c["ts"]), reverse=True)
                if len(deduped) > MAX_MENTIONS_TO_RESOLVE:
                    deduped = deduped[:MAX_MENTIONS_TO_RESOLVE]

                # Group candidates by (channel, thread_ts) — one replies-call per thread
                thread_groups: dict[tuple[str, str], list[dict]] = {}
                for c in deduped:
                    thread_groups.setdefault((c["channel_id"], c["thread_ts"]), []).append(c)

                async def _resolve_thread(ch_id: str, thread_ts: str) -> tuple[tuple[str, str], list[dict] | None]:
                    async with sem:
                        try:
                            data = await _slack_call_with_client(
                                client, "conversations.replies",
                                channel=ch_id, ts=thread_ts, limit="50",
                            )
                        except Exception as e:
                            errors.append({
                                "scope": "mentions",
                                "channel_id": ch_id,
                                "thread_ts": thread_ts,
                                "reason": str(e),
                            })
                            return (ch_id, thread_ts), None
                        return (ch_id, thread_ts), data.get("messages", [])

                thread_resolutions = await asyncio.gather(
                    *(_resolve_thread(cid, tts) for (cid, tts) in thread_groups.keys())
                )
                thread_msgs_by_key: dict[tuple[str, str], list[dict]] = {
                    k: v for k, v in thread_resolutions if v is not None
                }

                unresolved_mentions = []
                for (ch_id, thread_ts), group in thread_groups.items():
                    thread_msgs = thread_msgs_by_key.get((ch_id, thread_ts))
                    if thread_msgs is None:
                        continue

                    engaged = False
                    for tm in thread_msgs:
                        if tm.get("user") == my_user_id:
                            engaged = True
                            break
                        for r in tm.get("reactions", []):
                            if r.get("name") in _NAMED_REACTIONS and my_user_id in r.get("users", []):
                                engaged = True
                                break
                        if engaged:
                            break
                    if engaged:
                        continue

                    # Index thread messages by ts so we can check the matched
                    # message's CURRENT text — handles edited mentions in thread
                    # replies, not just the thread root.
                    thread_msgs_by_ts = {tm.get("ts", ""): tm for tm in thread_msgs}
                    parent = thread_msgs[0] if thread_msgs else {}
                    parent_text = parent.get("text", "") or ""

                    for c in group:
                        trigger = c["trigger"]
                        # For direct mentions, look at the matched message itself
                        # (mention may be in a thread reply, not the root).
                        # For broadcast triggers (@channel/@here), look at the root.
                        if trigger == "direct":
                            matched_msg = thread_msgs_by_ts.get(c["ts"], parent)
                            check_text = matched_msg.get("text", "") or ""
                        else:
                            check_text = parent_text

                        still_present = (
                            (trigger == "direct" and f"<@{my_user_id}>" in check_text) or
                            (trigger == "channel" and "<!channel>" in check_text) or
                            (trigger == "here" and "<!here>" in check_text)
                        )
                        if not still_present:
                            continue
                        unresolved_mentions.append({
                            "channel_id": c["channel_id"],
                            "channel_name": c["channel_name"],
                            "_author_id": c["author_id"],
                            "author": c["author_username"] or c["author_id"],
                            "text": c["text"],
                            "ts": c["ts"],
                            "thread_ts": c["thread_ts"],
                            "trigger": trigger,
                        })

                # Phase 3c: budget check — DMs always go in, then mentions, then channels
                items_so_far = len(unanswered_dms) + len(unresolved_mentions[:max(0, max_total_clamped - len(unanswered_dms))])
                budget_remaining_for_channels = max(0, max_total_clamped - items_so_far)

                # Cap channel candidates at MAX_CHANNELS_TO_SCAN, prioritizing
                # mention-channels (highest signal — something concerning the
                # user happened there), then starred, then unread/membership.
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

                if len(ranked_channels) > MAX_CHANNELS_TO_SCAN:
                    ranked_channels = ranked_channels[:MAX_CHANNELS_TO_SCAN]

                # Apply per-call budget for channels (we drop whole channels over budget)
                scan_channels = ranked_channels[:budget_remaining_for_channels] if budget_remaining_for_channels > 0 else []
                dropped_for_budget = ranked_channels[len(scan_channels):]
                for cid in dropped_for_budget:
                    errors.append({
                        "scope": "channel",
                        "channel_id": cid,
                        "reason": "budget_exceeded",
                    })

                # Phase 3d: fetch history for surviving channels
                async def _fetch_channel(ch_id: str) -> tuple[str, dict | None]:
                    async with sem:
                        try:
                            data = await _slack_call_with_client(
                                client, "conversations.history",
                                channel=ch_id,
                                oldest=str(since_unix),
                                limit=str(limit_per_channel_clamped),
                            )
                        except Exception as e:
                            errors.append({"scope": "channel", "channel_id": ch_id, "reason": str(e)})
                            return ch_id, None
                        msgs = data.get("messages", [])
                        truncated = bool(data.get("has_more"))
                        return ch_id, {"messages": msgs, "truncated": truncated}

                async def _channel_name(ch_id: str) -> tuple[str, str]:
                    async with sem:
                        try:
                            info = await _slack_call_with_client(client, "conversations.info", channel=ch_id)
                            ch_info = info.get("channel", {})
                            if ch_info.get("is_im"):
                                other = ch_info.get("user", "")
                                if other and other in users:
                                    return ch_id, f"DM with {users[other]}"
                                return ch_id, f"DM ({ch_id})"
                            name = ch_info.get("name") or ch_id
                            prefix = "" if ch_info.get("is_mpim") else "#"
                            return ch_id, f"{prefix}{name}"
                        except Exception:
                            return ch_id, ch_id

                ch_results = await asyncio.gather(*(_fetch_channel(cid) for cid in scan_channels))
                channel_activity = {}
                for ch_id, info in ch_results:
                    if not info:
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

                users = await _resolve_user_names(auth, config, all_user_ids, client=client, cache=usr_cache)

                for d in unanswered_dms:
                    uid = d.pop("_last_user_id", "")
                    d["person"] = users.get(uid, uid)
                for m in unresolved_mentions:
                    uid = m.pop("_author_id", "")
                    if uid and uid in users:
                        m["author"] = users[uid]

                # Resolve channel display names (depends on `users` for DM display)
                name_results = await asyncio.gather(*(_channel_name(cid) for cid in channel_activity.keys()))
                ch_names = dict(name_results)

                # Format messages for output
                formatted_activity: dict[str, dict] = {}
                for ch_id, info in channel_activity.items():
                    msgs = info["messages"]
                    if aggregate_threads:
                        rendered = []
                        for msg in msgs:
                            base = {
                                "ts": msg.get("ts", ""),
                                "user_id": msg.get("user", ""),
                                "user_name": users.get(msg.get("user", ""), msg.get("user", "")),
                                "text": msg.get("text", ""),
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
                        "messages": rendered,
                        "truncated": info["truncated"],
                    }
                channel_activity = formatted_activity

                # Apply max_total cap to mentions if needed (DMs are uncapped)
                capped_mentions = unresolved_mentions
                budget_for_mentions = max(0, max_total_clamped - len(unanswered_dms))
                if len(capped_mentions) > budget_for_mentions:
                    capped_mentions = capped_mentions[:budget_for_mentions]

                truncated_channels = [
                    cid for cid, info in channel_activity.items() if info.get("truncated")
                ]

                items_returned = (
                    len(unanswered_dms) + len(capped_mentions) + len(channel_activity)
                )

            payload = {
                "since": str(int(since_unix)),
                "scan_timestamp": int(time.time()),
                "my_user_id": my_user_id,
                "unanswered_dms": unanswered_dms,
                "unresolved_mentions": capped_mentions,
                "channel_activity": channel_activity,
                "summary": {
                    "channels_scanned": len(scan_channels),
                    "channels_with_activity": len(channel_activity),
                    "items_returned": items_returned,
                    "items_capped_at": max_total_clamped,
                    "truncated_channels": truncated_channels,
                    "errors": errors,
                },
            }

            if format == "json":
                return _wrap_untrusted(_json.dumps(payload, indent=2))
            return _wrap_untrusted(_format_catch_up_markdown(payload, since_unix))

        return await track_tool_call("slack_catch_up", _run())

    @_tool("slack_mark_read",
        annotations={"destructiveHint": True, "openWorldHint": True},
        meta={"anthropic/searchHint": "mark channel or DM as read"},
    )
    async def slack_mark_read(
        ctx: Context,
        channel: Annotated[str, "Channel or DM ID to mark as read"],
        ts: Annotated[str, "Timestamp of the last read message"],
    ) -> str:
        """Mark a channel or DM as read up to the given timestamp.

        Calls conversations.mark to set the read cursor. Disabled by default —
        set SLACK_MCP_MARK_READ_TOOL=true to enable.
        """
        async def _run() -> str:
            auth, config = _get_deps(ctx)
            if not config.mark_read_tool:
                raise ToolError(
                    "slack_mark_read is disabled. "
                    "Set SLACK_MCP_MARK_READ_TOOL=true to enable."
                )
            await _slack_call(
                auth, config, "conversations.mark",
                channel=channel, ts=ts,
                _cb=_get_cb(ctx),
            )
            return f"Marked {channel} as read up to {ts}."

        return await track_tool_call("slack_mark_read", _run())

    @_tool("slack_add_reaction",
        annotations={"destructiveHint": True, "openWorldHint": True},
        meta={"anthropic/searchHint": "add emoji reaction to a Slack message"},
    )
    async def slack_add_reaction(
        ctx: Context,
        channel: Annotated[str, "Channel ID where the message lives"],
        timestamp: Annotated[str, "Timestamp of the message to react to"],
        name: Annotated[str, "Emoji name without colons (e.g. 'thumbsup', 'eyes', 'white_check_mark')"],
    ) -> str:
        """Add an emoji reaction to a message.

        Disabled by default — set SLACK_MCP_REACTION_TOOLS=true to enable.
        """
        async def _run() -> str:
            auth, config = _get_deps(ctx)
            if not config.reaction_tools:
                raise ToolError(
                    "Reaction tools are disabled. "
                    "Set SLACK_MCP_REACTION_TOOLS=true to enable."
                )
            await _slack_call(
                auth, config, "reactions.add",
                channel=channel, timestamp=timestamp, name=name,
                _cb=_get_cb(ctx),
            )
            return f"Added :{name}: to message {channel}/{timestamp}."

        return await track_tool_call("slack_add_reaction", _run())

    @_tool("slack_remove_reaction",
        annotations={"destructiveHint": True, "openWorldHint": True},
        meta={"anthropic/searchHint": "remove emoji reaction from a Slack message"},
    )
    async def slack_remove_reaction(
        ctx: Context,
        channel: Annotated[str, "Channel ID where the message lives"],
        timestamp: Annotated[str, "Timestamp of the message to remove reaction from"],
        name: Annotated[str, "Emoji name without colons (e.g. 'thumbsup', 'eyes')"],
    ) -> str:
        """Remove an emoji reaction from a message.

        Disabled by default — set SLACK_MCP_REACTION_TOOLS=true to enable.
        """
        async def _run() -> str:
            auth, config = _get_deps(ctx)
            if not config.reaction_tools:
                raise ToolError(
                    "Reaction tools are disabled. "
                    "Set SLACK_MCP_REACTION_TOOLS=true to enable."
                )
            await _slack_call(
                auth, config, "reactions.remove",
                channel=channel, timestamp=timestamp, name=name,
                _cb=_get_cb(ctx),
            )
            return f"Removed :{name}: from message {channel}/{timestamp}."

        return await track_tool_call("slack_remove_reaction", _run())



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
        parts.append("_All caught up._")
    parts.append("")

    ms = payload.get("unresolved_mentions", [])
    parts.append(f"### Unresolved Mentions ({len(ms)})")
    if ms:
        for m in ms:
            trigger = m.get("trigger", "direct")
            tag = "@channel" if trigger == "channel" else ("@here" if trigger == "here" else "direct")
            parts.append(
                f"- **{m['author']}** in **{m.get('channel_name','')}** [{tag}]: "
                f"{m.get('text','')[:300]} `(channel: {m['channel_id']} | ts: {m['ts']})`"
            )
    else:
        parts.append("_No pending requests._")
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
    if summary.get("errors"):
        parts.append(f"- Errors: {len(summary['errors'])}")

    return "\n".join(parts)


# --- Helpers ---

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


def _format_user(user: dict, dm_channel_id: str | None = None) -> str:
    """Format a user profile for display."""
    profile = user.get("profile", {})
    parts = [
        f"## {profile.get('real_name', 'Unknown')}",
        f"- **Display name**: {profile.get('display_name', 'N/A')}",
        f"- **Email**: {profile.get('email', 'N/A')}",
        f"- **Title**: {profile.get('title', 'N/A')}",
        f"- **User ID**: {user.get('id', 'N/A')}",
    ]
    if dm_channel_id:
        parts.append(f"- **DM channel ID**: {dm_channel_id}")
    parts.extend([
        f"- **Status**: {profile.get('status_emoji', '')} {profile.get('status_text', '')}".strip(),
        f"- **Timezone**: {user.get('tz_label', 'N/A')}",
    ])
    return "\n".join(parts)
