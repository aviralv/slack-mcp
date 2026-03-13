"""Async HTTP client for the Slack API."""

from typing import Any

import httpx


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

    def __init__(self, base_url: str, xoxc_token: str, d_cookie: str):
        self._base_url = base_url.rstrip("/")
        self._xoxc_token = xoxc_token
        self._d_cookie = d_cookie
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
        url = f"{self._base_url}/{method}"
        response = await self._client.post(url, data=kwargs)
        response.raise_for_status()
        data = response.json()
        if not data.get("ok"):
            raise SlackAPIError(data.get("error", "unknown"), method)
        return data

    async def download(self, url: str) -> bytes:
        """GET a URL with auth headers and return raw bytes.

        Used for downloading files via url_private_download.
        """
        response = await self._client.get(url)
        response.raise_for_status()
        return response.content
