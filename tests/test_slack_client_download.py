"""Tests for SlackClient.download — covers redirect-following auth.

Regression: the original ``self._client.get(url)`` call did not follow
redirects, so a 302 from ``<workspace>.slack.com/files-pri/...`` to
``files.slack.com/files-pri/...`` surfaced as a raw error to the
caller. Fix: use a fresh ``httpx.AsyncClient(follow_redirects=True)``.

Note on huddle transcripts: ``mimetype: application/vnd.slack-huddle-transcript``
is intentionally gated by Slack. The 302-to-login on those is not an
auth/redirect bug; it's resource-type-level access control that no
client can bypass via the file download API. These tests cover the
normal-file happy path that the redirect-following fix unblocks.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from slack_mcp.slack_client import SlackClient


def _resp(status_code: int = 200, content: bytes = b"") -> MagicMock:
    """Build a fake httpx.Response."""
    r = MagicMock(spec=httpx.Response)
    r.status_code = status_code
    r.content = content
    r.raise_for_status = MagicMock(return_value=None)
    if status_code >= 400:
        r.raise_for_status.side_effect = httpx.HTTPStatusError(
            "boom", request=MagicMock(), response=r,
        )
    return r


class TestSlackClientDownload:
    async def test_returns_bytes_on_success(self):
        """Happy path: AsyncClient(follow_redirects=True) handles the chain."""
        captured_kwargs: list[dict] = []

        def _make_client(**ac_kwargs):
            captured_kwargs.append(ac_kwargs)
            client = AsyncMock()
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=False)
            client.get = AsyncMock(return_value=_resp(200, b"PNG_BYTES"))
            return client

        with patch("slack_mcp.slack_client.httpx.AsyncClient", side_effect=_make_client):
            slack = SlackClient("https://slack.com/api", "xoxc-test", "d-test")
            slack._client = AsyncMock()  # not used in download path
            result = await slack.download(
                "https://leanix.slack.com/files-pri/T123-F456/file.png"
            )

        assert result == b"PNG_BYTES"
        # Verify auth carried into the redirect-following client
        assert captured_kwargs[0]["headers"]["Authorization"] == "Bearer xoxc-test"
        assert captured_kwargs[0]["cookies"] == {"d": "d-test"}
        assert captured_kwargs[0]["follow_redirects"] is True

    async def test_4xx_raises(self):
        """File gone / unauthorized surfaces as HTTPStatusError to the caller."""
        def _make_client(**ac_kwargs):
            client = AsyncMock()
            client.__aenter__ = AsyncMock(return_value=client)
            client.__aexit__ = AsyncMock(return_value=False)
            client.get = AsyncMock(return_value=_resp(404, b""))
            return client

        with patch("slack_mcp.slack_client.httpx.AsyncClient", side_effect=_make_client):
            slack = SlackClient("https://slack.com/api", "xoxc-test", "d-test")
            slack._client = AsyncMock()
            with pytest.raises(httpx.HTTPStatusError):
                await slack.download("https://files.slack.com/missing")
