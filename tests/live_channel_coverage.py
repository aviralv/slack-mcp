"""Opt-in read-only validation of the installed Slack-MCP against real Slack.

Run with the installed tool's Python, not the checkout's editable environment:
  ~/.local/share/uv/tools/slack-mcp/bin/python tests/live_channel_coverage.py \
    --expected-commit <branch-sha> --since <epoch> --until <epoch> \
    --output session-notes/channel-coverage-proof.json

No messages or credentials are written to the proof; only coverage metadata.
"""

import argparse
import asyncio
import importlib.metadata
import json
from pathlib import Path
import sys

from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError


def unpack(result):
    for content in result.content:
        text = getattr(content, "text", "")
        if "[BEGIN UNTRUSTED CONTENT FROM Slack]\n" in text:
            return json.loads(text.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n", 1)[1]
                              .split("\n[END UNTRUSTED CONTENT", 1)[0])
    raise AssertionError("Missing Slack evidence payload")


async def validate(args):
    dist = importlib.metadata.distribution("slack-mcp")
    origin = json.loads(dist.read_text("direct_url.json"))
    assert origin["url"] == "https://github.com/aviralv/slack-mcp.git", origin["url"]
    commit = origin["vcs_info"]["commit_id"]
    assert commit == args.expected_commit, (commit, args.expected_commit)
    binary = str(Path(sys.prefix) / "bin" / "slack-mcp")
    proof = {"version": dist.version, "commit": commit, "source": origin["url"],
             "since": args.since, "until": args.until, "read_only": True}
    async with Client(StdioTransport(command=binary, args=[]), timeout=120) as client:
        tools = {t.name: t for t in await client.list_tools()}
        assert tools["slack_saved"].inputSchema["properties"]["limit"]["maximum"] == 50
        assert "cursor" in json.dumps(tools["slack_catch_up"].inputSchema)
        try:
            await client.call_tool("slack_saved", {"limit": 100})
        except ToolError:
            proof["oversized_saved_limit_rejected"] = True
        else:
            raise AssertionError("Saved-item schema accepted 100")
        saved = unpack(await client.call_tool("slack_saved", {"limit": 20}))
        proof["saved_items_returned"] = len(saved["items"])
        sections = unpack(await client.call_tool("slack_sections", {"payload": {}}))
        scope = sorted({m["id"] for section in sections["sections"] for m in section["members"]})
        assert scope, "No curated scope returned"
        base = {"since": args.since, "until": args.until, "channels": scope,
                "limit_per_channel": 15, "max_total": 50,
                "aggregate_threads": True, "format": "json"}
        pages, quiet, activity, errors, archived = [], set(), {}, [], set()
        cursor, seen_cursors = None, set()
        for _ in range(100):
            payload = dict(base)
            if cursor:
                payload["cursor"] = cursor
            page = unpack(await client.call_tool("slack_catch_up", {"payload": payload}))
            summary = page["summary"]
            assert summary["channels_with_activity"] == sum(
                bool(ch["messages"]) for ch in page["channel_activity"].values())
            quiet.update(summary["quiet_channels"])
            archived.update(summary["archived_channels"])
            activity.update(page["channel_activity"])
            errors.extend(summary["errors"])
            pages.append({"scanned": summary["channels_scanned"],
                          "active": summary["channels_with_activity"],
                          "quiet": len(summary["quiet_channels"]),
                          "deferred": len(summary["deferred_channels"]),
                          "history_truncated": len(summary["truncated_channels"]),
                          "errors": len(summary["errors"])})
            cursor = page["next_cursor"]
            if not cursor:
                break
            assert cursor not in seen_cursors, "Non-advancing catch-up cursor"
            seen_cursors.add(cursor)
        else:
            raise AssertionError("Catch-up page guard exceeded")
        blocked = {e["channel_id"] for e in errors if e.get("channel_id")}
        assert set(scope) <= quiet | set(activity) | blocked, "Silent channel omission"
        history_pages = 0
        unresolved_histories = []
        for cid, info in activity.items():
            if not info["truncated"]:
                continue
            cursor = info["next_cursor"]
            if not cursor:
                unresolved_histories.append(cid)
                continue
            seen = set()
            for _ in range(100):
                assert cursor not in seen, "Non-advancing history cursor"
                seen.add(cursor)
                result = unpack(await client.call_tool("slack_read", {"payload": {
                    "source": "channel", "channel": cid, "oldest": args.since,
                    "latest": args.until, "limit": 100, "cursor": cursor}}))
                history_pages += 1
                cursor = result["next_cursor"]
                if not cursor:
                    break
            else:
                unresolved_histories.append(cid)
        proof.update({"curated_channels": len(scope), "catch_up_pages": pages,
                      "unique_quiet_channels": len(quiet), "active_channels": len(activity),
                      "verified_archived_sidebar_channels": len(archived),
                      "history_continuation_pages": history_pages,
                      "blocked_channels": sorted(blocked), "errors": errors,
                      "unresolved_histories": unresolved_histories,
                      "channel_coverage_complete": not blocked and not unresolved_histories
                          and set(scope) <= quiet | set(activity),
                      "no_global_all_clear_claim": True})
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(json.dumps(proof, indent=2) + "\n")
        print(json.dumps(proof, indent=2))
        assert proof["channel_coverage_complete"], "Live coverage retains named gaps"
        assert not errors, "Live source errors must be investigated before merge"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--expected-commit", required=True)
    parser.add_argument("--since", required=True)
    parser.add_argument("--until", required=True)
    parser.add_argument("--output", required=True)
    asyncio.run(validate(parser.parse_args()))
