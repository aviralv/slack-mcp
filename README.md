# slack-mcp

Slack MCP server for Claude Code. Search messages, read channel history, send messages, and resolve Slack links — all powered by browser-extracted tokens from Firefox.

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

| Tool | Description |
|------|-------------|
| `slack_search` | Search messages and files |
| `slack_channel_history` | Read channel or DM history |
| `slack_send_message` | Send a message to a channel or DM |
| `slack_update_message` | Edit an existing message |
| `slack_resolve_link` | Parse a Slack permalink into message + thread |
| `slack_users` | Look up a user by name |
| `slack_my_starred` | List starred channels, DMs, and groups |
| `slack_thread` | Read thread replies |
| `slack_saved` | List "Save for later" items |
| `slack_batch_history` | Fetch history for multiple channels in one call |
| `slack_message_files` | List files attached to a message |
| `slack_download_file` | Download a file attachment to local disk |
| `slack_catch_up` | "What did I miss since X?" — composes DMs, mentions, and channel activity into one call |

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
