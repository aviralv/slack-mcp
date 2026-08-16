"""File intent tool: slack_files.

Pattern: `_slack_files_impl(ctx, payload)` is a plain async function
(testable without FastMCP). The `@mcp.tool` wrapper inside
`register_files` is a thin one-line call to the impl.
"""

from __future__ import annotations

import json as _json
import re
import tempfile
from pathlib import Path
from typing import Annotated

from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError

from slack_mcp.intent._helpers import (
    _get_deps,
    _slack_call,
    _slack_download,
    _slack_upload_external,
    _wrap_untrusted,
)
from slack_mcp.intent.schemas import (
    FilesDownload,
    FilesGetById,
    FilesList,
    FilesUpload,
    SlackFilesPayload,
)

_PERMALINK_RE = re.compile(r"archives/([A-Z0-9]+)/p(\d+)")
_USER_ID_RE = re.compile(r"^[UW][A-Z0-9]{8,}$")


def _file_metadata(f: dict) -> dict:
    return {
        "id": f.get("id"),
        "name": f.get("name"),
        "filetype": f.get("filetype"),
        "size": f.get("size"),
        "mimetype": f.get("mimetype"),
        "uploaded_by": f.get("user"),
    }


async def _slack_files_impl(
    ctx: Context,
    payload: SlackFilesPayload,
) -> str:
    """List file attachments on a message, or download a file by ID (FastMCP-independent body)."""
    auth, config = _get_deps(ctx)

    if isinstance(payload, FilesList):
        if payload.url:
            match = _PERMALINK_RE.search(payload.url)
            if not match:
                raise ToolError(f"Could not parse Slack permalink: {payload.url}")
            channel = match.group(1)
            raw_ts = match.group(2)
            msg_ts = raw_ts[:-6] + "." + raw_ts[-6:]
        else:
            channel = payload.channel  # type: ignore[assignment]
            msg_ts = payload.ts  # type: ignore[assignment]

        data = await _slack_call(
            auth, config, "conversations.history",
            channel=channel, oldest=msg_ts, latest=msg_ts,
            inclusive="true", limit="1",
        )
        messages = data.get("messages", [])
        files = messages[0].get("files", []) if messages else []

        file_meta = [_file_metadata(f) for f in files]
        return _wrap_untrusted(_json.dumps({
            "type": "file_list",
            "channel_id": channel,
            "ts": msg_ts,
            "files": file_meta,
        }, indent=2))

    if isinstance(payload, FilesGetById):
        info = await _slack_call(auth, config, "files.info", file=payload.file_id)
        file_meta = _file_metadata(info.get("file", {}))
        return _wrap_untrusted(_json.dumps({
            "type": "file_metadata",
            "file_id": payload.file_id,
            **file_meta,
        }, indent=2))

    if isinstance(payload, FilesDownload):
        info = await _slack_call(auth, config, "files.info", file=payload.file_id)
        file_meta = info.get("file", {})

        download_url = (
            file_meta.get("url_private_download")
            or file_meta.get("url_private")
        )
        if not download_url:
            raise ToolError(
                f"No download URL available for file {payload.file_id}. "
                "It may be an external link or snippet."
            )

        content = await _slack_download(auth, config, download_url)

        raw_filename = file_meta.get("name", f"{payload.file_id}.bin")
        filename = Path(raw_filename).name or f"{payload.file_id}.bin"

        dest = Path(payload.save_dir) if payload.save_dir else (
            Path(tempfile.gettempdir()) / "slack-mcp-files"
        )
        dest.mkdir(parents=True, exist_ok=True)
        filepath = (dest / filename).resolve()
        if not str(filepath).startswith(str(dest.resolve())):
            raise ToolError(f"Refusing to write outside target directory: {raw_filename}")
        filepath.write_bytes(content)

        return _wrap_untrusted(_json.dumps({
            "type": "file_downloaded",
            "file_id": payload.file_id,
            "path": str(filepath),
            "size_bytes": len(content),
            "mimetype": file_meta.get("mimetype"),
            "name": filename,
        }, indent=2))

    if isinstance(payload, FilesUpload):
        path = Path(payload.file_path).expanduser().resolve()
        if not path.is_file():
            raise ToolError(f"File does not exist or is not a regular file: {payload.file_path}")
        title = payload.title or path.name
        channel = payload.channel
        if _USER_ID_RE.match(channel):
            dm = await _slack_call(auth, config, "conversations.open", users=channel)
            channel = dm.get("channel", {}).get("id")
            if not channel:
                raise ToolError(f"Could not open DM for user {payload.channel}")
        data = await _slack_upload_external(
            auth,
            config,
            channel=channel,
            path=path,
            title=title,
            initial_comment=payload.initial_comment,
            thread_ts=payload.thread_ts,
        )
        files = data.get("files", [])
        file_id = files[0].get("id") if files else data.get("file", {}).get("id")
        return _wrap_untrusted(_json.dumps({
            "type": "file_uploaded",
            "file_id": file_id,
            "channel_id": channel,
            "thread_ts": payload.thread_ts,
            "title": title,
            "name": path.name,
            "size_bytes": path.stat().st_size,
        }, indent=2))

    raise RuntimeError(f"Unknown files variant: {type(payload)!r}")


def register_files(mcp: FastMCP) -> None:
    """Register slack_files on the FastMCP instance."""

    @mcp.tool(annotations={"openWorldHint": True})
    async def slack_files(
        ctx: Context,
        payload: Annotated[
            SlackFilesPayload,
            "List, fetch metadata, download, or upload files. action='list' takes url OR "
            "(channel+ts). action='get_by_id' and action='download' take file_id. "
            "action='upload' takes channel + file_path.",
        ],
    ) -> str:
        """List, fetch metadata, download, or upload Slack files."""
        return await _slack_files_impl(ctx, payload)
