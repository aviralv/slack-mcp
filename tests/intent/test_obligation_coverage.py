"""Global request acquisition, chronology and continuation regressions."""

from unittest.mock import AsyncMock, patch
import json

import pytest
from fastmcp.exceptions import ToolError
from pydantic import ValidationError

from slack_mcp.intent.reads import _slack_catch_up_impl
from slack_mcp.intent.schemas import SlackCatchUpPayload

SINCE = "1794326400"
UNTIL = "1794390791"
BASE = 1794340000


def msg(ts=BASE, text="<@UME> please review", user="UOTHER", channel="CIN", root=None, **extra):
    return {"ts": str(ts), "text": text, "user": user,
            "channel": {"id": channel, "name": "test"},
            **({"thread_ts": str(root)} if root is not None else {}), **extra}


def parse(raw):
    return json.loads(raw.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n")[1]
                      .split("\n[END UNTRUSTED CONTENT")[0])


@pytest.fixture
def scenario(mock_ctx):
    state = {"members": [{"id": "CIN"}], "search": {}, "groups": [], "own_posts": [[]], "threads": {}, "history": {}, "future_history": {}, "calls": [], "user": "UME"}

    async def api(method, **kwargs):
        state["calls"].append((method, kwargs))
        if method == "auth.test":
            return {"user_id": state["user"]}
        if method == "usergroups.list":
            return {"usergroups": state["groups"]}
        if method == "stars.list":
            return {"items": []}
        if method == "users.conversations":
            return {"channels": state["members"]}
        if method == "search.messages":
            if kwargs["query"].startswith("from:"):
                pages = state["own_posts"]
            else:
                trigger = "direct" if kwargs["query"].startswith("to:me") else "channel" if kwargs["query"].startswith("@channel") else "here" if kwargs["query"].startswith("@here") else "usergroup"
                pages = state["search"].get(trigger, [[]])
            index = int(kwargs.get("page", "1")) - 1
            batch = pages[index] if index < len(pages) else []
            if isinstance(batch, Exception):
                raise batch
            total = sum(len(p) if isinstance(p, list) else 1 for p in pages)
            return {"messages": {"matches": batch,
                    "paging": {"total": total, "pages": len(pages), "page": index + 1}}}
        if method == "conversations.replies":
            pages = state["threads"].get(kwargs["ts"])
            if pages is None:
                match = next(m for query_pages in [*state["search"].values(), state["own_posts"],
                             *[value for value in state["history"].values() if isinstance(value, list)]] for page in
                             (query_pages if query_pages and isinstance(query_pages[0], (list, Exception)) else [query_pages])
                             if isinstance(page, list) for m in page if m["ts"] == kwargs["ts"])
                pages = [[match]]
            index = int(kwargs.get("cursor", "reply:0").split(":")[1])
            page = pages[index]
            if isinstance(page, Exception):
                raise page
            if isinstance(page, dict):
                return page
            more = index + 1 < len(pages)
            return {"messages": page, "has_more": more,
                    "response_metadata": {"next_cursor": f"reply:{index + 1}" if more else ""}}
        if method == "conversations.history":
            if kwargs.get("limit") == "100" and kwargs["channel"] in state["future_history"]:
                pages = state["future_history"][kwargs["channel"]]
                index = int(kwargs.get("cursor", "history:0").split(":")[1])
                page = pages[index]
                if isinstance(page, dict):
                    return page
                more = index + 1 < len(pages)
                return {"messages": page, "has_more": more,
                        "response_metadata": {"next_cursor": f"history:{index + 1}" if more else ""}}
            return {"messages": state["history"].get(kwargs["channel"], [])}
        if method == "users.info":
            return {"user": {"profile": {"real_name": "Synthetic User"}}}
        if method == "conversations.info":
            return {"channel": {"id": kwargs["channel"], "name": "test"}}
        return {}

    mock_ctx.request_context.lifespan_context["auth"].get_credentials.return_value = ("fake", "fake")
    with patch("slack_mcp.intent.reads.SlackClient") as client:
        instance = AsyncMock()
        instance.api_call = AsyncMock(side_effect=api)
        client.return_value.__aenter__ = AsyncMock(return_value=instance)
        client.return_value.__aexit__ = AsyncMock(return_value=False)
        with patch("slack_mcp.intent.reads.time.time", return_value=int(UNTIL) + 1):
            yield state


async def call(ctx, **kwargs):
    return parse(await _slack_catch_up_impl(ctx, since=SINCE, until=UNTIL,
                                          channels=[], max_total=kwargs.pop("max_total", 500), format="json", **kwargs))


async def drain(ctx, first, **kwargs):
    pages = [first]
    cursor = first["next_obligation_cursor"]
    seen = set()
    while cursor:
        assert cursor not in seen
        seen.add(cursor)
        page = await call(ctx, obligation_cursor=cursor, **kwargs)
        pages.append(page)
        cursor = page["next_obligation_cursor"]
    return pages


async def test_simple_unresolved_request(scenario, mock_ctx):
    scenario["search"]["direct"] = [[msg()]]
    result = await call(mock_ctx)
    assert len(result["unresolved_mentions"]) == 1
    assert result["summary"]["obligations_complete"]


async def test_later_reply_resolves_request(scenario, mock_ctx):
    scenario["search"]["direct"] = [[msg()]]
    scenario["threads"][str(BASE)] = [[msg(), msg(BASE + 1, user="UME", text="Done")]]
    result = await call(mock_ctx)
    assert result["unresolved_mentions"] == []
    assert result["summary"]["obligations_complete"]


async def test_global_search_page_two_not_lost(scenario, mock_ctx):
    scenario["search"]["direct"] = [[msg(BASE + i, channel="COUTSIDE") for i in range(100)], [msg()]]
    result = await call(mock_ctx)
    assert len(result["unresolved_mentions"]) == 1
    assert result["summary"]["search_pages"]["direct"] == 2
    assert result["summary"]["obligations_complete"]


async def test_candidate_cap_is_resumable_not_a_drop(scenario, mock_ctx):
    scenario["search"]["direct"] = [[msg(BASE + i) for i in range(100)]]
    scenario["search"]["here"] = [[msg(BASE + 200, text="<!here> broadcast")]]
    first = await call(mock_ctx)
    assert first["next_obligation_cursor"]
    assert not first["summary"]["obligations_complete"]
    pages = await drain(mock_ctx, first)
    requests = [m for page in pages for m in page["unresolved_mentions"]]
    assert sum(m["trigger"] == "direct" for m in requests) == 100
    assert len({(m["channel_id"], m["ts"]) for m in requests}) == 101
    assert pages[-1]["summary"]["obligations_complete"]


async def test_reply_beyond_first_fifty_messages_resolves(scenario, mock_ctx):
    scenario["search"]["direct"] = [[msg()]]
    scenario["threads"][str(BASE)] = [[msg(BASE + i, text="<@UME> please review" if i == 0 else "discussion") for i in range(50)],
                                     [msg(BASE + 60, user="UME", text="Done")]]
    result = await call(mock_ctx)
    assert result["unresolved_mentions"] == []
    assert result["summary"]["thread_pages"] == 2
    assert result["summary"]["obligations_complete"]


async def test_old_reply_does_not_resolve_fresh_request(scenario, mock_ctx):
    newer = msg(BASE + 10, root=BASE, text="<@UME> new review request")
    scenario["search"]["direct"] = [[msg(), newer]]
    scenario["threads"][str(BASE)] = [[msg(), msg(BASE + 5, user="UME", text="Old item done"), newer]]
    result = await call(mock_ctx)
    assert [m["ts"] for m in result["unresolved_mentions"]] == [str(BASE + 10)]
    assert result["summary"]["obligations_complete"]


async def test_unstarred_read_dm_checked_without_unread_metadata(scenario, mock_ctx):
    scenario["members"].append({"id": "DOTHER", "is_im": True})
    scenario["history"]["DOTHER"] = [msg(text="Avi, please review", channel="DOTHER")]
    result = await call(mock_ctx)
    assert len(result["unanswered_dms"]) == 1
    assert result["summary"]["dms_scanned"] == 1
    assert result["summary"]["obligations_complete"]


async def test_plain_dm_search_hit_not_misclassified_as_mention(scenario, mock_ctx):
    dm = msg(channel="DOTHER", text="Please review this")
    scenario["members"].append({"id": "DOTHER", "is_im": True})
    scenario["history"]["DOTHER"] = [dm]
    scenario["search"]["direct"] = [[dm]]
    result = await call(mock_ctx)
    assert len(result["unanswered_dms"]) == 1
    assert not result["unresolved_mentions"]
    assert not any(method == "conversations.replies" for method, _ in scenario["calls"])


async def test_old_root_reaction_does_not_acknowledge_new_request(scenario, mock_ctx):
    old = msg(reactions=[{"name": "thumbsup", "users": ["UME"]}])
    newer = msg(BASE + 10, root=BASE)
    scenario["search"]["direct"] = [[old, newer]]
    scenario["threads"][str(BASE)] = [[old, newer]]
    result = await call(mock_ctx)
    assert [m["ts"] for m in result["unresolved_mentions"]] == [str(BASE + 10)]


async def test_reaction_on_this_request_resolves(scenario, mock_ctx):
    scenario["search"]["direct"] = [[msg(reactions=[{"name": "thumbsup", "users": ["UME"]}])]]
    result = await call(mock_ctx)
    assert not result["unresolved_mentions"]


async def test_edited_request_after_old_reply_stays_open(scenario, mock_ctx):
    edited = msg(edited={"ts": str(BASE + 10)})
    scenario["search"]["direct"] = [[edited]]
    scenario["threads"][str(BASE)] = [[edited, msg(BASE + 5, user="UME", text="Old content done")]]
    result = await call(mock_ctx)
    assert len(result["unresolved_mentions"]) == 1


async def test_reply_broadcast_uses_matched_message_not_root(scenario, mock_ctx):
    newer = msg(BASE + 10, root=BASE, text="<!here> new request")
    scenario["search"]["here"] = [[newer]]
    scenario["threads"][str(BASE)] = [[msg(text="Old topic"), newer]]
    result = await call(mock_ctx)
    assert [m["ts"] for m in result["unresolved_mentions"]] == [str(BASE + 10)]


async def test_incomplete_thread_retains_known_request_as_unverified(scenario, mock_ctx):
    scenario["search"]["direct"] = [[msg()]]
    scenario["threads"][str(BASE)] = [{"messages": [msg()], "has_more": True}]
    result = await call(mock_ctx)
    assert result["unresolved_mentions"][0]["resolution_status"] == "unverified_incomplete"
    assert not result["summary"]["obligations_complete"]


async def test_later_search_failure_preserves_first_page_evidence(scenario, mock_ctx):
    scenario["search"]["direct"] = [[msg()] + [msg(BASE + i, channel="COUTSIDE") for i in range(1, 100)], RuntimeError("page unavailable")]
    result = await call(mock_ctx)
    assert len(result["unresolved_mentions"]) == 1
    assert not result["summary"]["obligations_complete"]
    assert result["summary"]["errors"][0]["page"] == 2


async def test_output_overflow_preserves_dms_and_mentions(scenario, mock_ctx):
    for cid in ("DONE", "DTWO"):
        scenario["members"].append({"id": cid, "is_im": True})
        scenario["history"][cid] = [msg(channel=cid, text="Please review")]
    scenario["search"]["direct"] = [[msg()]]
    first = await call(mock_ctx, max_total=1)
    pages = await drain(mock_ctx, first, max_total=1)
    assert sum(len(p["unanswered_dms"]) for p in pages) == 2
    assert sum(len(p["unresolved_mentions"]) for p in pages) == 1
    assert all(p["summary"]["items_returned"] <= 1 for p in pages)
    assert pages[-1]["summary"]["obligations_complete"]


async def test_prior_failure_cannot_be_erased_by_final_obligation_page(scenario, mock_ctx):
    scenario["search"]["direct"] = [[msg(), msg(BASE + 1)]]
    scenario["threads"][str(BASE + 1)] = [RuntimeError("unavailable")]
    first = await call(mock_ctx, max_total=1)
    pages = await drain(mock_ctx, first, max_total=1)
    assert pages[-1]["summary"]["previous_obligations_incomplete"]
    assert not pages[-1]["summary"]["obligations_complete"]


async def test_dm_reply_and_stale_activity_not_flagged(scenario, mock_ctx):
    scenario["members"].extend([{"id": "DREPLIED", "is_im": True}, {"id": "DSTALE", "is_im": True}])
    scenario["history"]["DREPLIED"] = [msg(user="UME", text="Done", channel="DREPLIED")]
    scenario["history"]["DSTALE"] = [msg(int(SINCE) - 1, channel="DSTALE")]
    result = await call(mock_ctx)
    assert not result["unanswered_dms"]
    assert result["summary"]["dms_scanned"] == 2
    assert result["summary"]["dms_with_activity"] == 1


async def test_dm_reply_after_window_resolves_window_request(scenario, mock_ctx):
    scenario["members"].append({"id": "DOTHER", "is_im": True})
    scenario["history"]["DOTHER"] = [msg(channel="DOTHER", text="Please review")]
    scenario["future_history"]["DOTHER"] = [[msg(int(UNTIL) + 1, user="UME", text="Done", channel="DOTHER")]]
    result = await call(mock_ctx)
    assert not result["unanswered_dms"]
    assert result["summary"]["dm_resolution_pages"] == 1
    assert result["summary"]["obligations_complete"]


async def test_dm_reply_beyond_first_history_page_resolves(scenario, mock_ctx):
    scenario["members"].append({"id": "DOTHER", "is_im": True})
    scenario["history"]["DOTHER"] = [msg(channel="DOTHER", text="Please review")]
    scenario["future_history"]["DOTHER"] = [[msg(int(UNTIL) + i, channel="DOTHER", text="More context") for i in range(100)],
                                          [msg(int(UNTIL) + 100, user="UME", text="Done", channel="DOTHER")]]
    result = await call(mock_ctx)
    assert not result["unanswered_dms"]
    assert result["summary"]["dm_resolution_pages"] == 2
    assert result["summary"]["obligations_complete"]


async def test_incomplete_dm_reply_check_keeps_known_request_uncertain(scenario, mock_ctx):
    scenario["members"].append({"id": "DOTHER", "is_im": True})
    scenario["history"]["DOTHER"] = [msg(channel="DOTHER", text="Please review")]
    scenario["future_history"]["DOTHER"] = [{"messages": [msg(channel="DOTHER")], "has_more": True}]
    result = await call(mock_ctx)
    assert result["unanswered_dms"][0]["resolution_status"] == "unverified_incomplete"
    assert not result["summary"]["obligations_complete"]


async def test_group_dm_type_preserved(scenario, mock_ctx):
    scenario["members"].append({"id": "GMPIM", "is_mpim": True})
    scenario["history"]["GMPIM"] = [msg(channel="GMPIM", text="Please review")]
    result = await call(mock_ctx)
    assert result["unanswered_dms"][0]["channel_type"] == "mpim"


async def test_obligation_cursor_tampering_rejected(scenario, mock_ctx):
    scenario["search"]["direct"] = [[msg(), msg(BASE + 1)]]
    first = await call(mock_ctx, max_total=1)
    cursor = first["next_obligation_cursor"]
    with pytest.raises(ToolError, match="Invalid obligation cursor"):
        await call(mock_ctx, obligation_cursor=cursor[:-4] + "AAAA")


async def test_obligation_cursor_wrong_window_rejected(scenario, mock_ctx):
    scenario["search"]["direct"] = [[msg(), msg(BASE + 1)]]
    first = await call(mock_ctx, max_total=1)
    with pytest.raises(ToolError, match="same window/auth"):
        await _slack_catch_up_impl(mock_ctx, since=SINCE, until=str(int(UNTIL) + 1),
                                  obligation_cursor=first["next_obligation_cursor"])


async def test_obligation_cursor_wrong_user_rejected(scenario, mock_ctx):
    scenario["search"]["direct"] = [[msg(), msg(BASE + 1)]]
    first = await call(mock_ctx, max_total=1)
    scenario["user"] = "UANOTHER"
    with pytest.raises(ToolError, match="different Slack user"):
        await call(mock_ctx, obligation_cursor=first["next_obligation_cursor"])


async def test_membership_schema_drift_is_not_an_all_clear(scenario, mock_ctx):
    scenario["members"] = None
    result = await call(mock_ctx)
    assert not result["summary"]["obligations_complete"]
    assert result["summary"]["errors"]


async def test_dm_schema_drift_is_not_an_all_clear(scenario, mock_ctx):
    scenario["members"].append({"id": "DOTHER", "is_im": True})
    scenario["history"]["DOTHER"] = None
    result = await call(mock_ctx)
    assert not result["summary"]["obligations_complete"]
    assert result["summary"]["errors"][0]["scope"] == "dm"


async def test_thread_schema_drift_preserves_uncertain_request(scenario, mock_ctx):
    scenario["search"]["direct"] = [[msg()]]
    scenario["threads"][str(BASE)] = [{"has_more": False}]
    result = await call(mock_ctx)
    assert result["unresolved_mentions"][0]["resolution_status"] == "unverified_incomplete"
    assert not result["summary"]["obligations_complete"]


@pytest.mark.parametrize("tag", ["<@SOWN>", "<!subteam^SOWN|@teamproduct>"])
async def test_owned_usergroup_alias_is_global(scenario, mock_ctx, tag):
    scenario["groups"] = [{"id": "SOWN", "handle": "teamproduct", "users": ["UME"]}]
    scenario["search"]["usergroup"] = [[msg(text=f"{tag} please review")]]
    result = await call(mock_ctx)
    assert result["unresolved_mentions"][0]["trigger"] == "usergroup"
    assert result["unresolved_mentions"][0]["usergroup_ids"] == ["SOWN"]
    assert result["owned_usergroups"] == [{"id": "SOWN", "handle": "teamproduct"}]
    assert result["summary"]["obligations_complete"]


async def test_other_usergroup_is_not_our_obligation(scenario, mock_ctx):
    scenario["groups"] = [{"id": "SOTHER", "handle": "otherteam", "users": ["UOTHER"]}]
    scenario["search"]["direct"] = [[msg(text="<@SOTHER> please review")]]
    result = await call(mock_ctx)
    assert not result["unresolved_mentions"]


async def test_usergroup_from_inbox_and_handle_search_deduplicates(scenario, mock_ctx):
    scenario["groups"] = [{"id": "SOWN", "handle": "teamproduct", "users": ["UME"]}]
    group_msg = msg(text="<@SOWN> please review")
    scenario["search"]["direct"] = [[group_msg]]
    scenario["search"]["usergroup"] = [[group_msg]]
    result = await call(mock_ctx)
    assert len(result["unresolved_mentions"]) == 1


async def test_literal_mention_precedes_usergroup_trigger(scenario, mock_ctx):
    scenario["groups"] = [{"id": "SOWN", "handle": "teamproduct", "users": ["UME"]}]
    mixed = msg(text="<@UME> <@SOWN> please review")
    scenario["search"]["direct"] = [[mixed]]
    scenario["search"]["usergroup"] = [[mixed]]
    result = await call(mock_ctx)
    assert len(result["unresolved_mentions"]) == 1
    assert result["unresolved_mentions"][0]["trigger"] == "direct"


async def test_group_reply_root_comes_from_permalink(scenario, mock_ctx):
    scenario["groups"] = [{"id": "SOWN", "handle": "teamproduct", "users": ["UME"]}]
    reply = msg(BASE + 10, text="<@SOWN> please review")
    reply.pop("thread_ts", None)
    reply["permalink"] = f"https://test.slack.com/archives/CIN/p0?thread_ts={BASE}"
    scenario["search"]["usergroup"] = [[reply]]
    scenario["threads"][str(BASE)] = [[msg(text="Old topic"), reply]]
    result = await call(mock_ctx)
    assert result["unresolved_mentions"][0]["thread_ts"] == str(BASE)
    assert result["summary"]["obligations_complete"]


async def test_missing_usergroup_membership_is_not_full_coverage(scenario, mock_ctx):
    scenario["groups"] = [{"id": "SOWN", "handle": "teamproduct"}]
    result = await call(mock_ctx)
    assert not result["summary"]["usergroup_membership_complete"]
    assert not result["summary"]["obligations_complete"]


async def test_usergroup_output_continuation_preserves_provenance(scenario, mock_ctx):
    scenario["groups"] = [{"id": "SOWN", "handle": "teamproduct", "users": ["UME"]}]
    scenario["search"]["usergroup"] = [[msg(text="<@SOWN> review"), msg(BASE + 1, text="<@SOWN> review")]]
    first = await call(mock_ctx, max_total=1)
    pages = await drain(mock_ctx, first, max_total=1)
    assert sum(len(p["unresolved_mentions"]) for p in pages) == 2
    assert pages[-1]["unresolved_mentions"][0]["usergroup_ids"] == ["SOWN"]
    assert pages[-1]["summary"]["obligations_complete"]


async def test_changed_group_membership_keeps_deferred_request_uncertain(scenario, mock_ctx):
    scenario["groups"] = [{"id": "SOWN", "handle": "teamproduct", "users": ["UME"]}]
    scenario["search"]["usergroup"] = [[msg(text="<@SOWN> review"), msg(BASE + 1, text="<@SOWN> review")]]
    first = await call(mock_ctx, max_total=1)
    scenario["groups"][0]["users"] = []
    second = await call(mock_ctx, obligation_cursor=first["next_obligation_cursor"], max_total=1)
    assert second["unresolved_mentions"][0]["resolution_status"] == "unverified_incomplete"
    assert not second["summary"]["obligations_complete"]


async def test_unmentioned_participation_update_outside_watch_scope(scenario, mock_ctx):
    own = msg(BASE + 1, user="UME", root=BASE, text="My input")
    update = msg(BASE + 10, root=BASE, text="New information, no mention")
    scenario["own_posts"] = [[own]]
    scenario["threads"][str(BASE)] = [[msg(text="Old topic"), own, update]]
    result = await call(mock_ctx)
    assert not result["unresolved_mentions"]
    assert result["participated_threads"][0]["updates"][0]["ts"] == str(BASE + 10)
    assert result["participated_threads"][0]["verification_status"] == "verified"
    assert result["summary"]["obligations_complete"]


async def test_participation_reply_root_comes_from_permalink(scenario, mock_ctx):
    own = msg(BASE + 1, user="UME", text="My input")
    own.pop("thread_ts", None)
    own["permalink"] = f"https://test.slack.com/archives/CIN/p0?thread_ts={BASE}"
    scenario["own_posts"] = [[own]]
    scenario["threads"][str(BASE)] = [[msg(text="Old topic"), own, msg(BASE + 10, text="Update")]]
    result = await call(mock_ctx)
    assert result["participated_threads"][0]["thread_ts"] == str(BASE)


async def test_stale_participation_decays_after_48h(scenario, mock_ctx):
    stale = int(UNTIL) + 1 - 48 * 3600 - 1
    scenario["own_posts"] = [[msg(stale, user="UME", text="Old input")]]
    result = await call(mock_ctx)
    assert not result["participated_threads"]
    assert not any(method == "conversations.replies" for method, _ in scenario["calls"])


async def test_fresh_remention_overrides_stale_participation(scenario, mock_ctx):
    stale = int(UNTIL) + 1 - 48 * 3600 - 1
    root = msg(stale, user="UME", text="Old input")
    request = msg(root=stale)
    scenario["own_posts"] = [[root]]
    scenario["search"]["direct"] = [[request]]
    scenario["threads"][str(stale)] = [[root, request]]
    result = await call(mock_ctx)
    assert len(result["unresolved_mentions"]) == 1
    assert not result["participated_threads"]


async def test_acknowledged_thread_updates_not_resurfaced(scenario, mock_ctx):
    own = msg(BASE + 1, user="UME", root=BASE, text="My input")
    scenario["own_posts"] = [[own]]
    scenario["threads"][str(BASE)] = [[msg(text="Old topic"), own, msg(BASE + 10, text="Update"),
                                     msg(BASE + 20, user="UME", text="Acknowledged")]]
    result = await call(mock_ctx)
    assert not result["participated_threads"]


async def test_participation_output_overflow_is_resumable(scenario, mock_ctx):
    own_a = msg(BASE + 1, user="UME", root=BASE, text="Input A")
    own_b = msg(BASE + 101, user="UME", root=BASE + 100, text="Input B")
    scenario["own_posts"] = [[own_a, own_b]]
    scenario["threads"][str(BASE)] = [[msg(text="Old topic"), own_a, msg(BASE + 10, text="Update A")]]
    scenario["threads"][str(BASE + 100)] = [[msg(BASE + 100, text="Old topic"), own_b, msg(BASE + 110, text="Update B")]]
    first = await call(mock_ctx, max_total=1)
    pages = await drain(mock_ctx, first, max_total=1)
    assert sum(len(p["participated_threads"]) for p in pages) == 2
    assert pages[-1]["summary"]["obligations_complete"]


async def test_participation_source_failure_keeps_named_gap(scenario, mock_ctx):
    own = msg(BASE + 1, user="UME", root=BASE, text="My input")
    scenario["own_posts"] = [[own]]
    scenario["threads"][str(BASE)] = [RuntimeError("source unavailable")]
    result = await call(mock_ctx)
    assert result["participated_threads"][0]["verification_status"] == "unverified_incomplete"
    assert not result["summary"]["obligations_complete"]
    assert result["summary"]["errors"][0]["scope"] == "participation"


async def test_participation_references_other_group_without_assigning_it(scenario, mock_ctx):
    scenario["groups"] = [{"id": "SOTHER", "handle": "otherteam", "users": ["UOTHER"]}]
    own = msg(BASE + 1, user="UME", root=BASE, text="My input")
    scenario["own_posts"] = [[own]]
    scenario["threads"][str(BASE)] = [[msg(text="Old topic"), own, msg(BASE + 10, text="<@SOTHER> handles this")]]
    result = await call(mock_ctx)
    assert not result["unresolved_mentions"]
    assert result["usergroup_references"] == [{"id": "SOTHER", "handle": "otherteam", "is_member": False}]


async def test_participation_at_exact_48h_boundary_is_included(scenario, mock_ctx):
    boundary = int(UNTIL) + 1 - 48 * 3600
    own = msg(boundary, user="UME", text="Input at boundary")
    scenario["own_posts"] = [[own]]
    scenario["threads"][str(boundary)] = [[own, msg(text="Update")]]
    result = await call(mock_ctx)
    assert len(result["participated_threads"]) == 1


async def test_own_search_and_seed_processing_page_two_are_not_lost(scenario, mock_ctx):
    latest = [msg(BASE + 1000 + i, user="UME", text="Recent input") for i in range(100)]
    older = msg(BASE + 1, user="UME", root=BASE, text="Earlier input")
    scenario["own_posts"] = [latest, [older]]
    scenario["threads"][str(BASE)] = [[msg(text="Old topic"), older, msg(BASE + 10, text="Update")]]
    first = await call(mock_ctx)
    assert first["summary"]["participation_search_pages"] == 2
    assert first["next_obligation_cursor"]
    pages = await drain(mock_ctx, first)
    assert sum(len(p["participated_threads"]) for p in pages) == 1
    assert pages[-1]["summary"]["obligations_complete"]


async def test_dm_thread_reply_resolves_inbound(scenario, mock_ctx):
    scenario["members"].append({"id": "DOTHER", "is_im": True})
    inbound = msg(channel="DOTHER", text="Please review", root=BASE, reply_count=1)
    scenario["history"]["DOTHER"] = [inbound]
    scenario["threads"][str(BASE)] = [[inbound, msg(BASE + 1, user="UME", text="Done in thread", root=BASE)]]
    result = await call(mock_ctx)
    assert not result["unanswered_dms"]
    assert result["summary"]["obligations_complete"]


async def test_continuation_reuses_verified_membership_snapshot(scenario, mock_ctx):
    scenario["search"]["direct"] = [[msg(), msg(BASE + 1)]]
    first = await call(mock_ctx, max_total=1)
    before = sum(method == "users.conversations" for method, _ in scenario["calls"])
    second = await call(mock_ctx, obligation_cursor=first["next_obligation_cursor"], max_total=1)
    assert second["summary"]["membership_snapshot_reused"]
    assert sum(method == "users.conversations" for method, _ in scenario["calls"]) == before
    await call(mock_ctx)
    assert sum(method == "users.conversations" for method, _ in scenario["calls"]) == before + 1


def test_cursor_types_must_be_followed_independently():
    with pytest.raises(ValidationError, match="independently"):
        SlackCatchUpPayload(since=SINCE, cursor="channel-page", obligation_cursor="obligation-page")
