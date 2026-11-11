"""Opt-in live, read-only global coverage verification with a metadata trace.

Run using the installed tool's Python after installing the feature branch.
Only IDs, timestamps, coverage and response markers are retained—no message
bodies or credentials. The trace wrapper forwards API calls unchanged.
"""

import argparse
import asyncio
import importlib.metadata
import json
from pathlib import Path
import sys
import time

from fastmcp import Client
from fastmcp.client.transports import StdioTransport

from live_channel_coverage import unpack
from slack_mcp.auth import TokenManager
from slack_mcp.config import SlackConfig
from slack_mcp.intent._helpers import _slack_call

PROGRAM = r'''
import json, os, re
from slack_mcp.intent import reads
from slack_mcp.server import main
from slack_mcp.intent._helpers import _unescape_slack_text, _NAMED_REACTIONS
original = reads._slack_call_with_client
path = os.environ["SLACK_COVERAGE_TRACE"]
def meta(m):
    text = _unescape_slack_text(m.get("text", "") or "")
    ch = m.get("channel") or {}
    return {"ts": str(m.get("ts", "")), "user": m.get("user", ""),
            "channel_id": ch.get("id"), "root": m.get("thread_ts") or (re.search(r"thread_ts=([\d.]+)", m.get("permalink", "") or "").group(1) if re.search(r"thread_ts=([\d.]+)", m.get("permalink", "") or "") else m.get("ts")),
            "group_tags": sorted(set(re.findall(r"<@([^>|]+)>", text)) | set(re.findall(r"<!subteam\^([^|>]+)", text))),
            "mentions": re.findall(r"<@([UW][A-Z0-9]+)>", text),
            "here": "<!here>" in text, "channel": "<!channel>" in text,
            "edited": (m.get("edited") or {}).get("ts"),
            "threaded": bool(m.get("reply_count") or m.get("thread_ts")),
            "reaction_users": sorted({u for r in m.get("reactions", [])
                                      if r.get("name") in _NAMED_REACTIONS for u in r.get("users", [])})}
async def traced(client, method, **kwargs):
    event = {"method": method, "args": {k:v for k,v in kwargs.items()
             if k in ("channel", "ts", "oldest", "latest", "limit", "query", "page", "inclusive")},
             "has_cursor": bool(kwargs.get("cursor"))}
    try:
        data = await original(client, method, **kwargs)
        if method == "auth.test": event["user_id"] = data.get("user_id")
        if method == "users.conversations":
            event["members"] = [{"id": c.get("id"), "im": bool(c.get("is_im")), "mpim": bool(c.get("is_mpim"))}
                                for c in data.get("channels", [])]
        if method == "stars.list":
            event["starred_dms"] = [i.get("channel", {}).get("id") for i in data.get("items", [])
                                    if i.get("type") == "im" and isinstance(i.get("channel"), dict)]
        if method == "usergroups.list":
            event["groups"] = [{"id": g["id"], "handle": g["handle"],
                               "is_member": not g.get("date_delete") and os.environ["SLACK_EXPECTED_UID"] in g.get("users", [])}
                              for g in data.get("usergroups", [])]
        if method == "search.messages":
            result = data.get("messages", {})
            event["matches"] = [meta(m) for m in result.get("matches", [])]
            event["paging"] = result.get("paging") or result.get("pagination") or {}
        if method in ("conversations.history", "conversations.replies"):
            event["messages"] = [meta(m) for m in data.get("messages", [])]
            event["more"] = bool(data.get("has_more"))
            event["next"] = bool(data.get("response_metadata", {}).get("next_cursor"))
        return data
    except Exception as exc:
        event["error"] = type(exc).__name__
        raise
    finally:
        with open(path, "a") as f: f.write(json.dumps(event) + "\n")
reads._slack_call_with_client = traced
main()
'''


async def validate(args):
    started = time.monotonic()
    dist = importlib.metadata.distribution("slack-mcp")
    origin = json.loads(dist.read_text("direct_url.json"))
    assert origin["url"] == "https://github.com/aviralv/slack-mcp.git"
    assert origin["vcs_info"]["commit_id"] == args.expected_commit
    output = Path(args.output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    trace_path = output.with_suffix(".trace.jsonl")
    trace_path.write_text("")
    trace_path.chmod(0o600)
    config = SlackConfig()
    auth = TokenManager(config.token_path, config.firefox_profile_base)
    auth.ensure_authenticated()
    expected_uid = (await _slack_call(auth, config, "auth.test"))["user_id"]
    transport = StdioTransport(command=str(Path(sys.prefix) / "bin" / "python"),
                               args=["-u", "-c", PROGRAM], env={"SLACK_COVERAGE_TRACE": str(trace_path), "SLACK_EXPECTED_UID": expected_uid})
    pages, dms, mentions, threads, errors = [], {}, {}, {}, []
    async with Client(transport, timeout=180) as client:
        tools = {t.name: t for t in await client.list_tools()}
        assert "obligation_cursor" in json.dumps(tools["slack_catch_up"].inputSchema)
        base = {"since": args.since, "until": args.until, "channels": [],
                "format": "json", "max_total": args.max_total}
        cursor, seen = None, set()
        for _ in range(100):
            payload = dict(base)
            if cursor: payload["obligation_cursor"] = cursor
            page = unpack(await client.call_tool("slack_catch_up", {"payload": payload}))
            summary = page["summary"]
            errors.extend(summary["errors"])
            dms.update({m["channel_id"]: m for m in page["unanswered_dms"]})
            mentions.update({(m["channel_id"], m["ts"]): m for m in page["unresolved_mentions"]})
            threads.update({(t["channel_id"], t["thread_ts"]): t for t in page["participated_threads"]})
            assert summary["items_returned"] <= args.max_total
            assert page["next_cursor"] is None
            pages.append({k: summary[k] for k in ("dms_scanned", "dms_with_activity", "dm_resolution_pages",
                          "mention_candidates", "mentions_checked", "search_pages", "thread_pages",
                          "deferred_obligations", "obligations_complete", "obligation_continuation_page",
                          "participation_search_pages", "participation_cutoff", "participation_seeds",
                          "participation_threads_checked", "participation_thread_pages", "usergroup_membership_complete",
                          "usergroup_search_pages")})
            cursor = page["next_obligation_cursor"]
            if summary["errors"] or not cursor: break
            assert cursor not in seen
            seen.add(cursor)
        else:
            raise AssertionError("Live obligation page guard exceeded")
        complete = page["summary"]["obligations_complete"]
        actor = page["my_user_id"]
        assert actor == expected_uid
    trace = [json.loads(line) for line in trace_path.read_text().splitlines()]
    if errors or any("error" in event for event in trace):
        proof = {"version": dist.version, "commit": args.expected_commit,
                 "source": origin["url"], "since": args.since, "until": args.until,
                 "global_pages": pages, "errors": errors, "obligations_complete": complete,
                 "read_only": True, "status": "source_failure_do_not_merge",
                 "resume_cursor": cursor, "max_total": args.max_total}
        output.write_text(json.dumps(proof, indent=2) + "\n")
        output.chmod(0o600)
        print(json.dumps(proof, indent=2))
        raise AssertionError("Live source failure; proof/trace preserved, do not merge")
    members = {m["id"] for e in trace if e["method"] == "users.conversations" for m in e["members"]}
    expected_dm_pool = {m["id"] for e in trace if e["method"] == "users.conversations"
                        for m in e["members"] if m["im"] or m["mpim"]}
    expected_dm_pool |= {cid for e in trace if e["method"] == "stars.list" for cid in e["starred_dms"]}
    window_reads = [e for e in trace if e["method"] == "conversations.history" and e["args"].get("limit") == "2"]
    checked_dms = {e["args"]["channel"] for e in window_reads}
    assert expected_dm_pool <= checked_dms, "Some member DMs were not actually read"
    since, until = float(args.since), float(args.until)
    latest_window = {}
    for event in window_reads:
        valid = [m for m in event["messages"] if since <= float(m["ts"]) < until]
        if valid: latest_window[event["args"]["channel"]] = max(valid, key=lambda m: float(m["ts"]))
    expected_pending_dms = set()
    for cid, m in latest_window.items():
        if not m["user"] or m["user"] == actor: continue
        replies = [e for e in trace if e["method"] == "conversations.history"
                   and e["args"].get("limit") == "100" and e["args"].get("channel") == cid]
        assert replies, "Active inbound DM had no actual current reply check"
        answered = any(x["user"] == actor and float(x["ts"]) > float(m["ts"])
                       for e in replies for x in e["messages"])
        if m["threaded"] and not answered:
            thread_replies = [e for e in trace if e["method"] == "conversations.replies"
                              and e["args"].get("channel") == cid and e["args"].get("ts") == m["root"]]
            assert thread_replies, "Threaded DM had no actual reply check"
            answered = any(x["user"] == actor and float(x["ts"]) > float(m["ts"])
                           for e in thread_replies for x in e["messages"])
            if not answered:
                assert not thread_replies[-1]["more"] and not thread_replies[-1]["next"]
        if not answered:
            assert not replies[-1]["more"] and not replies[-1]["next"], "DM reply check was truncated"
            expected_pending_dms.add(cid)
    assert expected_pending_dms == set(dms), "DM result does not match observed source chronology"
    own_groups = {g["id"]: g["handle"] for e in trace if e["method"] == "usergroups.list"
                  for g in e["groups"] if g["is_member"]}
    searches = [e for e in trace if e["method"] == "search.messages"]
    search_pages = {}
    candidates = {}
    for e in searches:
        query = e["args"]["query"]
        search_pages.setdefault(query, set()).add(int(e["args"]["page"]))
        required_pages = int(e["paging"].get("pages", e["paging"].get("page_count", 1)))
        assert set(range(1, required_pages + 1)) <= {int(x["args"]["page"]) for x in searches if x["args"]["query"] == query}
        if query.startswith("from:"):
            continue
        trigger = ("direct" if query.startswith("to:me") else "channel" if query.startswith("@channel")
                   else "here" if query.startswith("@here") else "usergroup")
        for m in e["matches"]:
            if m["channel_id"] not in members or not since <= float(m["ts"]) < until: continue
            group_tags = set(m["group_tags"]) & set(own_groups)
            effective = trigger
            if trigger == "direct" and actor not in m["mentions"]:
                if not group_tags: continue
                effective = "usergroup"
            if trigger == "usergroup" and not group_tags: continue
            key = (m["channel_id"], m["ts"])
            existing = candidates.get(key)
            ranks = {"direct": 0, "usergroup": 1, "channel": 2, "here": 3}
            if existing is None or ranks[effective] < ranks[existing[1]]:
                candidates[key] = (m, effective)
    expected_mentions = set()
    for key, (candidate, trigger) in candidates.items():
        reads = [e for e in trace if e["method"] == "conversations.replies"
                 and e["args"]["channel"] == key[0] and e["args"]["ts"] == candidate["root"]]
        assert reads, "Known mention was never source-verified"
        assert not reads[-1]["more"] and not reads[-1]["next"], "Thread resolution did not exhaust source pages"
        current = {m["ts"]: m for e in reads for m in e["messages"]}
        matched = current.get(key[1])
        if not matched or matched["user"] == actor: continue
        present = (bool(set(matched["group_tags"]) & set(own_groups)) if trigger == "usergroup"
                   else actor in matched["mentions"] if trigger == "direct" else matched[trigger])
        if not present: continue
        request_ts = max(float(matched["ts"]), float(matched["edited"] or matched["ts"]))
        answered = any(m["user"] == actor and float(m["ts"]) > request_ts for m in current.values())
        if not answered and actor not in matched["reaction_users"]: expected_mentions.add(key)
    assert expected_mentions == set(mentions), "Mention result disagrees with observed source chronology"
    own_seeds = {}
    cutoff = float(pages[0]["participation_cutoff"])
    for event in searches:
        if not event["args"]["query"].startswith("from:"): continue
        for m in event["matches"]:
            if m["user"] != actor or float(m["ts"]) < cutoff: continue
            key = (m["channel_id"], m["root"])
            own_seeds[key] = max(own_seeds.get(key, 0), float(m["ts"]))
    expected_updates = {}
    for key, touch in own_seeds.items():
        reads = [e for e in trace if e["method"] == "conversations.replies"
                 and e["args"]["channel"] == key[0] and e["args"]["ts"] == key[1]]
        assert reads, "A participating thread was silently omitted"
        assert not reads[-1]["more"] and not reads[-1]["next"]
        current = {m["ts"]: m for e in reads for m in e["messages"]}
        latest_touch = max([touch] + [float(m["ts"]) for m in current.values() if m["user"] == actor])
        updates = {m["ts"] for m in current.values() if m["user"] != actor
                   and float(m["ts"]) > latest_touch and since <= float(m["ts"]) < until}
        if updates: expected_updates[key] = updates
    assert set(expected_updates) == set(threads), "Participating-thread result disagrees with source recency"
    for key, update_ts in expected_updates.items():
        assert update_ts == {m["ts"] for m in threads[key]["updates"]}
    proof = {"version": dist.version, "commit": args.expected_commit, "source": origin["url"],
             "since": args.since, "until": args.until, "read_only": True,
             "source_trace_contains_bodies_or_credentials": False,
             "global_pages": pages, "unique_dm_conversations_actually_read": len(checked_dms),
             "member_dm_mpim_pool": len(expected_dm_pool), "active_window_conversations": len(latest_window),
             "pending_dm_signals": len(dms), "pending_mention_signals": len(mentions),
             "participated_thread_updates": len(threads), "owned_usergroups": own_groups,
             "participation_roots_actually_verified": len(own_seeds),
             "search_pages_actually_read": {q: sorted(p) for q,p in search_pages.items()},
             "source_chronology_matches_tool_results": True, "errors": errors,
             "obligations_complete": complete, "signals_are_not_automatic_todos": True,
             "elapsed_seconds": round(time.monotonic() - started, 2), "max_total": args.max_total}
    output.write_text(json.dumps(proof, indent=2) + "\n")
    output.chmod(0o600)
    print(json.dumps(proof, indent=2))
    assert complete and not errors, "Live global coverage retains gaps; do not merge"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--expected-commit", required=True)
    parser.add_argument("--since", required=True)
    parser.add_argument("--until", required=True)
    parser.add_argument("--max-total", type=int, default=50)
    parser.add_argument("--output", required=True)
    asyncio.run(validate(parser.parse_args()))
