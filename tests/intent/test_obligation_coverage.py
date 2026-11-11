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
            "thread_ts": str(ts if root is None else root), **extra}


def parse(raw):
    return json.loads(raw.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n")[1]
                      .split("\n[END UNTRUSTED CONTENT")[0])


@pytest.fixture
def scenario(mock_ctx):
    state = {"members": [{"id": "CIN"}], "search": {}, "threads": {}, "history": {}, "future_history": {}, "calls": [], "user": "UME"}

    async def api(method, **kwargs):
        state["calls"].append((method, kwargs))
        if method == "auth.test":
            return {"user_id": state["user"]}
        if method == "stars.list":
            return {"items": []}
        if method == "users.conversations":
            return {"channels": state["members"]}
        if method == "search.messages":
            trigger = "direct" if kwargs["query"].startswith("to:me") else "channel" if kwargs["query"].startswith("@channel") else "here"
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
                match = next(m for query_pages in state["search"].values() for page in query_pages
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


def test_cursor_types_must_be_followed_independently():
    with pytest.raises(ValidationError, match="independently"):
        SlackCatchUpPayload(since=SINCE, cursor="channel-page", obligation_cursor="obligation-page")
