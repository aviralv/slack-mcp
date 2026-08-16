"""Write-side intent tools: slack_write, slack_react.

Each tool is implemented as a plain async `_<tool>_impl(ctx, payload)`
function (testable without FastMCP) and registered via a thin
`@mcp.tool`-decorated wrapper in `register_writes`.
"""

from __future__ import annotations

import json as _json
from typing import Annotated

from fastmcp import Context, FastMCP

from slack_mcp.intent._helpers import (
    _get_deps,
    _slack_call,
    _wrap_untrusted,
)
from slack_mcp.intent.schemas import (
    ReactAdd,
    ReactRemove,
    SlackReactPayload,
    SlackWritePayload,
    WriteDelete,
    WriteMarkRead,
    WritePin,
    WriteSend,
    WriteUnpin,
    WriteUpdate,
)


async def _slack_react_impl(
    ctx: Context,
    payload: SlackReactPayload,
) -> str:
    """Add or remove an emoji reaction (FastMCP-independent body)."""
    auth, config = _get_deps(ctx)

    if isinstance(payload, ReactAdd):
        method = "reactions.add"
        result_type = "reaction_added"
    elif isinstance(payload, ReactRemove):
        method = "reactions.remove"
        result_type = "reaction_removed"
    else:
        raise RuntimeError(f"Unknown react variant: {type(payload)!r}")

    await _slack_call(
        auth, config, method,
        channel=payload.channel,
        timestamp=payload.timestamp,
        name=payload.name,
    )

    return _wrap_untrusted(_json.dumps({
        "type": result_type,
        "channel_id": payload.channel,
        "ts": payload.timestamp,
        "name": payload.name,
    }, indent=2))


async def _slack_write_impl(
    ctx: Context,
    payload: SlackWritePayload,
) -> str:
    """Send, update, or mark a Slack message read (FastMCP-independent body)."""
    auth, config = _get_deps(ctx)

    if isinstance(payload, WriteSend):
        params: dict = {"channel": payload.channel, "text": payload.text}
        if payload.thread_ts:
            params["thread_ts"] = payload.thread_ts
        data = await _slack_call(auth, config, "chat.postMessage", **params)
        return _wrap_untrusted(_json.dumps({
            "type": "message_sent",
            "channel_id": payload.channel,
            "ts": data.get("ts", ""),
        }, indent=2))

    if isinstance(payload, WriteUpdate):
        data = await _slack_call(
            auth, config, "chat.update",
            channel=payload.channel, ts=payload.ts, text=payload.text,
        )
        return _wrap_untrusted(_json.dumps({
            "type": "message_updated",
            "channel_id": payload.channel,
            "ts": data.get("ts", payload.ts),
        }, indent=2))

    if isinstance(payload, WriteMarkRead):
        await _slack_call(
            auth, config, "conversations.mark",
            channel=payload.channel, ts=payload.ts,
        )
        return _wrap_untrusted(_json.dumps({
            "type": "marked_read",
            "channel_id": payload.channel,
            "ts": payload.ts,
        }, indent=2))

    if isinstance(payload, WriteDelete):
        await _slack_call(
            auth, config, "chat.delete",
            channel=payload.channel, ts=payload.ts,
        )
        return _wrap_untrusted(_json.dumps({
            "type": "message_deleted",
            "channel_id": payload.channel,
            "ts": payload.ts,
        }, indent=2))

    if isinstance(payload, WritePin):
        await _slack_call(
            auth, config, "pins.add",
            channel=payload.channel, timestamp=payload.ts,
        )
        return _wrap_untrusted(_json.dumps({
            "type": "message_pinned",
            "channel_id": payload.channel,
            "ts": payload.ts,
        }, indent=2))

    if isinstance(payload, WriteUnpin):
        await _slack_call(
            auth, config, "pins.remove",
            channel=payload.channel, timestamp=payload.ts,
        )
        return _wrap_untrusted(_json.dumps({
            "type": "message_unpinned",
            "channel_id": payload.channel,
            "ts": payload.ts,
        }, indent=2))

    raise RuntimeError(f"Unknown write variant: {type(payload)!r}")


def register_writes(mcp: FastMCP) -> None:
    """Register slack_write and slack_react on the FastMCP instance."""

    @mcp.tool(
        annotations={"destructiveHint": True, "openWorldHint": True},
    )
    async def slack_react(
        ctx: Context,
        payload: Annotated[
            SlackReactPayload,
            "Add or remove a reaction. action='add' or 'remove'. "
            "Both take channel + timestamp + name (emoji without colons).",
        ],
    ) -> str:
        """Add or remove an emoji reaction on a Slack message."""
        return await _slack_react_impl(ctx, payload)

    @mcp.tool(
        annotations={"destructiveHint": True, "openWorldHint": True},
    )
    async def slack_write(
        ctx: Context,
        payload: Annotated[
            SlackWritePayload,
            "Send, update, mark-read, delete, pin, or unpin on a channel. "
            "action='send' takes channel + text + optional thread_ts. "
            "action='update' takes channel + ts + text. "
            "action='mark_read', 'pin', and 'unpin' take channel + ts. "
            "action='delete' takes channel + ts + confirm=true.",
        ],
    ) -> str:
        """Write, update, delete, pin, unpin, or mark read in Slack."""
        return await _slack_write_impl(ctx, payload)
