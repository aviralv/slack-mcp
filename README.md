# slack-mcp

Slack MCP server for Claude Code. 8 intent-shaped tools for searching, reading, writing, and navigating Slack — all powered by browser-extracted tokens from Firefox.

## Prerequisites

- macOS
- [Firefox](https://www.mozilla.org/firefox/)
- Signed into `app.slack.com` in Firefox

## Setup

```bash
# Install
uv tool install git+https://github.com/aviralv/slack-mcp.git

# Extract tokens from Firefox (one-time, or when tokens expire)
slack-mcp-auth

# Add to Claude Code
claude mcp add slack-mcp -- slack-mcp
```

## Tools

| Tool | Purpose |
|------|---------|
| `slack_search` | Search messages and files by query |
| `slack_catch_up` | "What did I miss since X?" — composes DMs, mentions, and channel activity |
| `slack_saved` | List "Save for later" items (covers reminders via due dates) |
| `slack_read` | Read messages — `source=channel\|channels\|thread\|link` |
| `slack_write` | Write messages — `action=send\|update\|mark_read\|delete\|pin\|unpin` |
| `slack_react` | Add or remove a reaction — `action=add\|remove` |
| `slack_files` | List, fetch metadata, download, or upload files — `action=list\|get_by_id\|download\|upload` |
| `slack_lookup` | Resolve user or channel by name — `type=user\|users\|channel\|channels` |

## Channel coverage

`slack_catch_up` accepts an optional `channels` list for the **activity** pool.
Pass watched/sidebar channel IDs here so scope is applied before paging; DMs
and mentions are still checked globally. Omitting it preserves the existing
member-channel pool when `until` is supplied (starred/unread otherwise).

- Activity reads run in pages of 50 channels. Follow top-level `next_cursor`
  with the **same absolute `since` / `until`** until it is null. Continuation
  pages return activity only; retain the first page's DM/mention findings.
- Explicit archived sidebar targets are metadata-verified: public archives
  and private archives where you are still a member are read in the same
  window and listed in `summary.archived_channels`. Unknown/inaccessible
  targets remain named gaps, never assumed quiet.
- Quiet channels do not consume `max_total` and are not counted as active.
  Active output overflow is preserved in the continuation, not dropped.
- A truncated channel history carries a `slack_read`-compatible `next_cursor`.
  Read it using `source="channel"`, the same `oldest` / `latest`, and that
  cursor until exhausted. Retain errors and incomplete state across pages.
- `summary.channel_coverage_complete` and `summary.obligations_complete` are
  separate. Empty partial/error results are **not** an all-clear. Completion
  of the final page cannot erase a failure on an earlier page.

```json
{"payload": {"since": "1794326400", "until": "1794385379", "channels": ["C06JC8DATN3"], "format": "json"}}
```

`slack_saved` accepts **1–50 items** (default 20), matching the live endpoint.

## How Auth Works

1. `slack-mcp-auth` reads Firefox's unencrypted SQLite storage:
   - `xoxc-` token from `app.slack.com` localStorage
   - `d` cookie from `cookies.sqlite`
2. Saves both to `~/.claude/tokens/slack-token.json`
3. The MCP server reads this file on startup
4. On `invalid_auth`, re-extracts automatically from Firefox

The `d` cookie lasts ~400 days. The `xoxc` token lifetime is less clear — re-extract if auth fails.

## Configuration

All settings have sensible defaults. Override via environment variables:

| Variable | Default | Description |
|----------|---------|-------------|
| `SLACK_MCP_TOKEN_PATH` | `~/.claude/tokens/slack-token.json` | Token file location |
| `SLACK_MCP_FIREFOX_PROFILE_BASE` | `~/Library/Application Support/Firefox/Profiles` | Firefox profiles directory |
