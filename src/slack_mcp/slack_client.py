"""Async HTTP client for the Slack API."""

from __future__ import annotations

import json as _json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from slack_mcp.resilience import CircuitBreaker


class SlackAPIError(Exception):
    """Raised when a Slack API call returns ok=false."""

    def __init__(self, error: str, method: str):
        self.error = error
        self.method = method
        super().__init__(f"Slack API error on {method}: {error}")


class SlackClient:
    """Async Slack API client using httpx.

    Sends xoxc token as Bearer header and d cookie on every request.
    """

    def __init__(
        self,
        base_url: str,
        xoxc_token: str,
        d_cookie: str,
        cb: CircuitBreaker | None = None,
    ):
        self._base_url = base_url.rstrip("/")
        self._xoxc_token = xoxc_token
        self._d_cookie = d_cookie
        self._cb = cb
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "SlackClient":
        self._client = httpx.AsyncClient(
            headers={
                "Authorization": f"Bearer {self._xoxc_token}",
            },
            cookies={"d": self._d_cookie},
            timeout=30.0,
        )
        return self

    async def __aexit__(self, *args):
        if self._client:
            await self._client.aclose()

    async def api_call(self, method: str, **kwargs: Any) -> dict:
        """POST to a Slack API method. Raises SlackAPIError on ok=false."""
        if self._cb is not None:
            return await self._cb.call(lambda: self._raw_api_call(method, **kwargs))
        return await self._raw_api_call(method, **kwargs)

    async def _raw_api_call(self, method: str, **kwargs: Any) -> dict:
        """Execute the actual HTTP POST. Separated for circuit breaker wrapping."""
        url = f"{self._base_url}/{method}"
        response = await self._client.post(url, data=kwargs)
        response.raise_for_status()
        data = response.json()
        if not data.get("ok"):
            raise SlackAPIError(data.get("error", "unknown"), method)
        return data

    async def download(self, url: str) -> bytes:
        """GET a URL with auth headers and return raw bytes.

        Used for downloading files via url_private_download. Slack file
        URLs commonly redirect between ``<workspace>.slack.com`` and
        ``files.slack.com``; both accept the ``xoxc`` Bearer + ``d``
        cookie combo, so we just need to follow the redirect chain.

        The original bare ``self._client.get(url)`` call did not follow
        redirects, surfacing a raw 302 to the caller. Fix: use a fresh
        client with ``follow_redirects=True``.
        """
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {self._xoxc_token}"},
            cookies={"d": self._d_cookie},
            timeout=30.0,
            follow_redirects=True,
        ) as client:
            response = await client.get(url)
            response.raise_for_status()
            return response.content

    async def upload_external(
        self,
        *,
        channel: str,
        path: Path,
        title: str,
        initial_comment: str | None = None,
        thread_ts: str | None = None,
    ) -> dict:
        """Upload a local file through Slack's external upload flow."""
        content = path.read_bytes()
        upload = await self.api_call(
            "files.getUploadURLExternal",
            filename=path.name,
            length=str(len(content)),
        )
        upload_url = upload.get("upload_url")
        file_id = upload.get("file_id")
        if not upload_url or not file_id:
            raise SlackAPIError("missing_upload_url", "files.getUploadURLExternal")

        response = await self._client.post(
            upload_url,
            files={"file": (path.name, content)},
        )
        response.raise_for_status()

        params: dict[str, Any] = {
            "files": _json.dumps([{"id": file_id, "title": title}]),
            "channel_id": channel,
        }
        if initial_comment:
            params["initial_comment"] = initial_comment
        if thread_ts:
            params["thread_ts"] = thread_ts
        return await self.api_call("files.completeUploadExternal", **params)
