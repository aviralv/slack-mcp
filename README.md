# slack-mcp

Slack MCP server for Claude Code. 8 intent-shaped tools for searching, reading, writing, and navigating Slack, powered by credentials from Edge or Firefox.

## Prerequisites

- macOS
- Edge with the optional `edge` dependency, or [Firefox](https://www.mozilla.org/firefox/)
- Signed into `app.slack.com` in the selected browser
- For Edge: the exact **Profile Path** from `edge://version`, expected Slack user ID, and workspace hostname. Multiple profiles are supported; the connector never guesses which one to use.

## Setup

```bash
# Install with Edge support (Firefox remains available)
uv tool install 'slack-mcp[edge] @ git+https://github.com/aviralv/slack-mcp.git'

# Choose the work profile explicitly; copy its Profile Path from edge://version.
# Set these in the MCP server environment too, not only the setup shell.
export SLACK_MCP_EDGE_PROFILE_PATH="$HOME/Library/Application Support/Microsoft Edge/Profile 2"
export SLACK_MCP_EXPECTED_USER_ID="U_YOUR_SLACK_ID"
export SLACK_MCP_EXPECTED_WORKSPACE="example.slack.com"

# Explicitly consent to reading the one Edge Safe Storage Keychain item.
# The host app also needs macOS app-data access to Microsoft Edge.app.
export SLACK_MCP_EDGE_KEYCHAIN_ACCESS=true

# Edge can stay open. Credentials are never printed.
slack-mcp-auth --source edge

# Firefox-only install / explicit acquisition is still supported:
# uv tool install git+https://github.com/aviralv/slack-mcp.git
# slack-mcp-auth --source firefox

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

## Recent direct-conversation context

Set `include_recent_dms=true` to return **all active one-to-one and group DMs**
(`im` / `mpim`) in the fixed scan window, including outbound-last and already
handled exchanges. The default is `false` for compatibility. `channels` still
controls channel activity independently: `channels=[]` with this flag scans
recent DMs plus global requests, without opting in any normal channels.
Omit `channels` to retain the tool's existing broad member-channel option.

```json
{"payload": {"since": "1794326400", "until": "1794385379", "channels": [], "include_recent_dms": true, "format": "json"}}
```

- Context is returned in **`dm_activity`**, separately from `channel_activity`
  and `unanswered_dms`. Each conversation has its verified type, name, messages,
  truncation flag and history cursor. It is information, not an assigned Todo.
- Recent-DM discovery reuses the global IM/MPIM activity check; quiet DMs are
  not added to the activity pool. Resolution never suppresses context.
- Activity (including DMs) shares the existing output budget and `next_cursor`.
  Reuse `include_recent_dms=true` and the same absolute window on every page;
  drain each truncated DM history with `slack_read` as for channel histories.
- `summary.dm_activity_coverage_complete` is conservative: only true when this
  setting is enabled, discovery and the activity stream/history samples are
  complete, and no earlier activity/discovery gap remains. Retain every earlier
  error/flag; the final page cannot erase it. Obligation continuations do not
  repeat recent-DM activity.
- Existing tool builds reject the new parameter. Install this build and restart
  the running MCP process before enabling it; reconnect alone does not reload it.

## Global requests

Global DM/MPIM discovery uses the full membership list, not optional unread
fields or `stars.list`. The latest in-window inbound is checked against current
Avi replies, including replies after `until` and on later history pages. A DM
candidate is a conversation awaiting a reply—not an automatically assigned Todo.

Mention searches include literal user and verified user-group aliases (both
`<@S…>` and legacy `<!subteam^…>` forms), plus `@channel` and `@here`.
`owned_usergroups` / `usergroup_references` identify handles and current
membership; a reference to another group is not an Avi assignment.

`participated_threads` discovers authored activity over the last **48 hours**,
resolves reply parents from Slack permalinks when `thread_ts` is absent, and
returns unmentioned updates after the user's latest participation. A later
user reply suppresses already-handled updates; a fresh direct/group mention
still ships even if prior participation is older than 48 hours. Full current
thread context accompanies each update for caller-side interpretation. These
are informational signals, not automatically assigned tasks.

Mention, group, own-post and resolution searches paginate. An old
reply/reaction elsewhere in a thread does not acknowledge a fresh request.
Replies must follow the matched request; reactions must be on it. Known
requests whose source verification fails remain visibly unverified.

- Follow `next_obligation_cursor` as `obligation_cursor` with the **same
  window and auth**, independently of `next_cursor`. Never send both cursors.
  Global continuations do not repeat channel activity; channel continuations
  do not repeat global checks. Aggregate both streams before claiming coverage.
- The 100-candidate resolution limit is a processing page for mentions and
  participating threads. Output-budget overflow and unprocessed candidates
  are retained, not dropped.
- Continuation membership discovery reuses an auth-bound, in-process snapshot
  for up to **300 seconds** to avoid repeated membership RPCs. Fresh scans
  always rediscover membership; a restart/expired snapshot falls back to the
  API. Snapshots retain IDs/type flags, not message bodies or credentials.
- Rate-limit errors expose `error_code=rate_limited` / `retry_after_s`; retain
  the partial result/cursor and respect backoff before another attempt.
  A one-entry stress budget is not the normal 50-entry scan budget.
- Search, thread and DM resolution reads each have a **100-page guard**;
  membership discovery retains its 20-page guard. Missing/repeated cursors,
  schema drift and API errors report incomplete coverage. No all-clear follows
  a partial/error page, even if the last continuation succeeds.
- Obligation cursors contain IDs, timestamps and completeness state—not
  message bodies or credentials. They are signed and bound to the current
  window/user/auth; after auth rotates, start a fresh scan.

## How Auth Works

1. Reuses existing cached credentials until Slack returns `invalid_auth`. When expected identity is configured, validates cached credentials against that user/workspace before use. This first cache load requires reachable `auth.test`; an outage can block startup even with a valid saved pair.
2. Acquires from **Edge first, Firefox second** by default, at first setup or on refresh:
   - Edge: reads the explicitly selected profile **while Edge stays open**. It follows LevelDB's CURRENT manifest, verifies manifest/WAL/table-block checksums, requires declared logs/tables, reads only the exact Slack `localConfig_v2` records, and resolves the newest state independently for each origin key, and pairs its token candidates with the one unpartitioned `.slack.com` root `d` cookie. It decrypts supported macOS `v10` cookie data using the existing Edge Safe Storage item, verifying the schema-24 domain hash. External read-only `auth.test` must identify exactly one matching user/workspace pair before saving.
   - Firefox: retains SQLite extraction of the `xoxc-` token and raw `d` cookie, using private temporary directories. If expected identity is configured, Firefox must pass that same user/workspace check before saving; legacy unpinned Firefox-only setup remains supported.
3. Saves the pair atomically with mode `0600` to `~/.claude/tokens/slack-token.json`. The credential file records its source; values are never printed. Concurrent refreshes are serialized per manager; requests that failed on an older pair reuse another request's refreshed pair.

`slack-mcp-auth --source edge|firefox` selects one source; `--source auto` uses configured order. `--edge-profile`, `--expected-user`, `--expected-workspace`, and `--allow-keychain-read` override setup environment variables for that invocation only.

**Edge safeguards and limits:** acquisition makes no browser launch, profile copy, lock-file changes, broad browser-data dumps, Keychain modifications, or security/policy overrides. It decodes only exact Slack config values and reads only the exact Slack cookie row. It refuses debug/trace logging, partial/corrupt reads, missing required tables/logs, deleted latest records, conflicting records, unsupported cookie formats, and snapshots whose eligible file membership or signatures change during reading. Inconclusive candidate checks (including HTTP 429/5xx) abort selection rather than establish a unique identity. A changing snapshot can be retried with Edge left open. Keychain access requires explicit consent and may produce a normal user-controlled macOS prompt; permission must never be bypassed. A blocked source falls back to Firefox; if both fail, authentication remains unavailable.

**Verified locally:** active Edge `Default` profile, plaintext Slack JSON with two token candidates, `v10`/schema-24 cookie decryption and domain-hash verification, and external `auth.test` matching the expected user/workspace. No browser was launched and no credentials were saved during this test. Other profiles/Edge versions, unattended Keychain prompts, token expiry/rotation, production connector recovery, and scanner coverage remain unverified. Re-extraction does not mint a new Slack session or bypass conditional access.

For a local disk-acquisition test that **does not save credentials**, leave Edge open and run:

```bash
PYTHONPATH=src .venv/bin/python -m slack_mcp.edge_disk_auth \
  --edge-profile "$SLACK_MCP_EDGE_PROFILE_PATH" \
  --expected-user "$SLACK_MCP_EXPECTED_USER_ID" \
  --expected-workspace "$SLACK_MCP_EXPECTED_WORKSPACE" --allow-keychain-read
```

For an access-only check without Keychain access, use `python -m slack_mcp.edge_disk_probe --edge-profile PATH`. Add `--inspect-slack-token --expected-workspace HOST` to check the exact Slack config format; it emits counts, not tokens.

The `d` cookie's observed lifetime was approximately 400 days in prior experiments; current policy and `xoxc` lifetime remain unverified.

## Configuration

Override via environment variables. Edge requires an explicit profile and expected identity; these values have no automatic defaults:

| Variable | Default | Description |
|----------|---------|-------------|
| `SLACK_MCP_TOKEN_PATH` | `~/.claude/tokens/slack-token.json` | Token file location |
| `SLACK_MCP_FIREFOX_PROFILE_BASE` | `~/Library/Application Support/Firefox/Profiles` | Firefox profiles directory |
| `SLACK_MCP_AUTH_SOURCES` | `["edge","firefox"]` | JSON array in acquisition order; use `["firefox"]` to retain Firefox-only behavior |
| `SLACK_MCP_EDGE_PROFILE_PATH` | unset | Exact profile directory from `edge://version` (`Default`, `Profile 1`, etc.); never guessed |
| `SLACK_MCP_EDGE_KEYCHAIN_ACCESS` | `false` | Explicit consent to read only Microsoft Edge Safe Storage for Slack cookie decryption; does not grant OS permissions |
| `SLACK_MCP_EXPECTED_USER_ID` | unset | Slack user ID pin for all sources/cache when configured; required for Edge |
| `SLACK_MCP_EXPECTED_WORKSPACE` | unset | Workspace hostname pin for all sources/cache when configured; required for Edge, e.g. `example.slack.com` |
