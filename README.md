# slack-mcp

Slack MCP server for Claude Code. 8 intent-shaped tools for searching, reading, writing, and navigating Slack — all powered by browser-extracted tokens from Firefox.

## Prerequisites

- macOS
- [Firefox](https://www.mozilla.org/firefox/)
- Signed into `app.slack.com` in Firefox

## Setup

```bash
# Install
uv tool install git+https://github.tools.sap/I578221/slack-mcp.git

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
