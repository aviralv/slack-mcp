"""Regression tests for complete, scoped channel-activity paging."""

import json
from unittest.mock import AsyncMock, patch

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from pydantic import ValidationError

from slack_mcp.intent.reads import _slack_catch_up_impl, register_reads
from slack_mcp.intent.schemas import SlackCatchUpPayload

SINCE = "1781222400"
UNTIL = "1781308800"
TS = "1781250000.000"


def parse(raw):
    return json.loads(raw.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n")[1]
                      .split("\n[END UNTRUSTED CONTENT")[0])


@pytest.fixture
def api_fixture(mock_ctx):
    members = [f"C{i:03d}" for i in range(60)]
    histories = {}
    calls = []
    mentions = []

    async def api(method, **kwargs):
        calls.append((method, kwargs))
        if method == "auth.test":
            return {"user_id": "UME"}
        if method == "usergroups.list":
            return {"usergroups": []}
        if method == "stars.list":
            return {"items": []}
        if method == "users.conversations":
            return {"channels": [{"id": cid, "unread_count": 0} for cid in members]}
        if method == "search.messages":
            if kwargs["query"].startswith("from:"):
                return {"messages": {"matches": []}}
            return {"messages": {"matches": mentions if kwargs["query"].startswith("to:me") else []}}
        if method == "conversations.history":
            data = histories.get(kwargs["channel"], {"messages": [], "has_more": False})
            if isinstance(data, Exception):
                raise data
            return data
        if method == "conversations.replies":
            return {"messages": [{"user": "UOTHER", "ts": TS, "text": "<@UME> please review"}]}
        if method == "conversations.info":
            cid = kwargs["channel"]
            info = {"id": cid, "name": cid.lower()}
            if cid in ("CPUBLICARCH", "CMEMBERARCH", "CPRIVATEARCH"):
                info.update({"is_archived": True, "is_private": cid != "CPUBLICARCH",
                             "is_member": cid == "CMEMBERARCH"})
            return {"channel": info}
        if method == "users.info":
            return {"user": {"profile": {"real_name": "Other"}}}
        return {}

    mock_ctx.request_context.lifespan_context["auth"].get_credentials.return_value = ("xoxc", "d")
    with patch("slack_mcp.intent.reads.SlackClient") as client:
        instance = AsyncMock()
        instance.api_call = AsyncMock(side_effect=api)
        client.return_value.__aenter__ = AsyncMock(return_value=instance)
        client.return_value.__aexit__ = AsyncMock(return_value=False)
        yield members, histories, calls, mentions


def active(text="activity", **extra):
    return {"messages": [{"user": "UOTHER", "ts": TS, "text": text}], **extra}


async def catch_up(ctx, **kwargs):
    return parse(await _slack_catch_up_impl(ctx, since=SINCE, until=UNTIL, format="json", **kwargs))


async def test_channels_after_old_50_ceiling_remain_reachable(mock_ctx, api_fixture):
    members, histories, calls, _ = api_fixture
    histories["C059"] = active("last channel")
    first = await catch_up(mock_ctx)
    assert first["channel_activity"] == {}
    assert first["summary"]["channels_scanned"] == 50
    assert first["summary"]["channels_with_activity"] == 0
    assert not first["summary"]["channel_coverage_complete"]
    assert first["next_cursor"]
    second = await catch_up(mock_ctx, cursor=first["next_cursor"])
    assert list(second["channel_activity"]) == ["C059"]
    assert second["summary"]["channels_scanned"] == 10
    assert second["summary"]["channel_coverage_complete"]
    assert second["next_cursor"] is None
    scanned = {p["channel"] for method, p in calls if method == "conversations.history"}
    assert scanned == set(members)


async def test_curated_scope_applies_before_channel_page_limit(mock_ctx, api_fixture):
    _, histories, calls, mentions = api_fixture
    histories["C059"] = active()
    mentions.append({"channel": {"id": "C001", "name": "outside"},
                     "ts": TS, "user": "UOTHER", "text": "<@UME> please review"})
    result = await catch_up(mock_ctx, channels=["C059"])
    assert list(result["channel_activity"]) == ["C059"]
    assert result["unresolved_mentions"][0]["channel_id"] == "C001"
    assert result["summary"]["channels_scanned"] == 1
    assert result["summary"]["channel_coverage_complete"]
    scanned = [p["channel"] for method, p in calls if method == "conversations.history"]
    assert scanned == ["C059"]


async def test_quiet_channels_never_consume_output_budget(mock_ctx, api_fixture):
    _, histories, _, _ = api_fixture
    histories["C001"] = active("one")
    histories["C002"] = active("two")
    result = await catch_up(mock_ctx, channels=["C000", "C001", "C002"], max_total=1)
    assert list(result["channel_activity"]) == ["C001"]
    assert result["summary"]["quiet_channels"] == ["C000"]
    assert result["summary"]["deferred_channels"] == ["C002"]
    assert result["summary"]["channels_with_activity"] == 1
    second = await catch_up(mock_ctx, max_total=1, cursor=result["next_cursor"])
    assert list(second["channel_activity"]) == ["C002"]
    assert second["next_cursor"] is None


async def test_obligations_cannot_starve_activity_continuation(mock_ctx, api_fixture):
    _, histories, calls, mentions = api_fixture
    histories["C059"] = active()
    mentions.append({"channel": {"id": "C001"}, "ts": TS,
                     "user": "UOTHER", "text": "<@UME> please review"})
    first = await catch_up(mock_ctx, channels=["C059"], max_total=1)
    assert first["unresolved_mentions"]
    assert not first["channel_activity"]
    assert first["next_cursor"]
    search_count = sum(method == "search.messages" for method, _ in calls)
    second = await catch_up(mock_ctx, max_total=1, cursor=first["next_cursor"])
    assert list(second["channel_activity"]) == ["C059"]
    assert not second["unresolved_mentions"]
    assert second["summary"]["continuation_page"]
    assert not second["summary"]["obligations_complete"]
    assert sum(method == "search.messages" for method, _ in calls) == search_count


async def test_history_cursor_is_slack_read_compatible(mock_ctx, api_fixture):
    _, histories, _, _ = api_fixture
    histories["C059"] = active(has_more=True, response_metadata={"next_cursor": "hist-next"})
    result = await catch_up(mock_ctx, channels=["C059"])
    assert result["channel_activity"]["C059"]["next_cursor"] == "channel:hist-next"
    assert result["summary"]["truncated_channels"] == ["C059"]
    assert not result["summary"]["channel_coverage_complete"]
    assert result["next_cursor"] is None


async def test_empty_truncated_history_is_not_quiet_or_complete(mock_ctx, api_fixture):
    _, histories, _, _ = api_fixture
    histories["C059"] = {"messages": [], "has_more": True,
                          "response_metadata": {"next_cursor": "hist-next"}}
    result = await catch_up(mock_ctx, channels=["C059"])
    assert result["summary"]["quiet_channels"] == []
    assert result["summary"]["channels_with_activity"] == 0
    assert not result["summary"]["channel_coverage_complete"]
    assert result["channel_activity"]["C059"]["next_cursor"]


async def test_failed_channel_is_not_quiet_or_complete(mock_ctx, api_fixture):
    _, histories, _, _ = api_fixture
    histories["C059"] = RuntimeError("permission denied")
    result = await catch_up(mock_ctx, channels=["C059"])
    assert result["summary"]["quiet_channels"] == []
    assert not result["summary"]["channel_coverage_complete"]
    assert result["summary"]["errors"][0]["channel_id"] == "C059"


async def test_unverified_membership_is_reported(mock_ctx, api_fixture):
    result = await catch_up(mock_ctx, channels=["CUNKNOWN"])
    assert not result["summary"]["channel_coverage_complete"]
    assert result["summary"]["errors"][0]["reason"] == "not_in_membership"


@pytest.mark.parametrize("channel", ["CPUBLICARCH", "CMEMBERARCH"])
async def test_readable_archived_sidebar_target_is_not_dropped(mock_ctx, api_fixture, channel):
    _, histories, _, _ = api_fixture
    histories[channel] = active("archive activity in requested window")
    result = await catch_up(mock_ctx, channels=[channel])
    assert result["summary"]["archived_channels"] == [channel]
    assert list(result["channel_activity"]) == [channel]
    assert result["summary"]["channel_coverage_complete"]
    assert result["summary"]["errors"] == []


async def test_unjoined_private_archive_is_not_assumed_readable(mock_ctx, api_fixture):
    _, _, calls, _ = api_fixture
    result = await catch_up(mock_ctx, channels=["CPRIVATEARCH"])
    assert result["summary"]["archived_channels"] == []
    assert not result["summary"]["channel_coverage_complete"]
    assert not any(method == "conversations.history" for method, _ in calls)


async def test_explicit_empty_scope_still_checks_global_mentions(mock_ctx, api_fixture):
    _, _, _, mentions = api_fixture
    mentions.append({"channel": {"id": "C001"}, "ts": TS,
                     "user": "UOTHER", "text": "<@UME> please review"})
    result = await catch_up(mock_ctx, channels=[])
    assert result["unresolved_mentions"]
    assert not result["channel_activity"]
    assert result["summary"]["channels_scanned"] == 0


async def test_prior_page_failure_cannot_turn_into_final_all_clear(mock_ctx, api_fixture):
    _, histories, _, _ = api_fixture
    histories["C001"] = RuntimeError("permission denied")
    histories["C059"] = active()
    first = await catch_up(mock_ctx)
    assert first["next_cursor"]
    second = await catch_up(mock_ctx, cursor=first["next_cursor"])
    assert second["next_cursor"] is None
    assert second["summary"]["previous_pages_incomplete"]
    assert not second["summary"]["channel_coverage_complete"]


async def test_cursor_rejects_different_window(mock_ctx, api_fixture):
    first = await catch_up(mock_ctx)
    with pytest.raises(ToolError, match="same since/until"):
        await _slack_catch_up_impl(mock_ctx, since=SINCE, until="1781308801",
                                 cursor=first["next_cursor"])


@pytest.mark.parametrize("cursor", ["wrong", "catch-up:!", "catch-up:e30="])
async def test_invalid_cursor_rejected(mock_ctx, cursor):
    with pytest.raises(ToolError, match="Invalid catch-up cursor"):
        await catch_up(mock_ctx, cursor=cursor)


async def test_continuation_markdown_never_claims_dm_all_clear(mock_ctx, api_fixture):
    first = await catch_up(mock_ctx)
    raw = await _slack_catch_up_impl(mock_ctx, since=SINCE, until=UNTIL,
                                   cursor=first["next_cursor"], format="markdown")
    assert "Not checked on this continuation page" in raw
    assert "All caught up" not in raw


async def test_exposed_schema_has_scope_and_continuation():
    mcp = FastMCP("coverage")
    register_reads(mcp)
    async with Client(mcp) as client:
        tools = {t.name: t for t in await client.list_tools()}
    schema = tools["slack_catch_up"].inputSchema
    assert "channels" in str(schema)
    assert "cursor" in str(schema)
    assert SlackCatchUpPayload(since=SINCE, channels=[]).channels == []
    with pytest.raises(ValidationError):
        SlackCatchUpPayload(since=SINCE, channels=[""])
