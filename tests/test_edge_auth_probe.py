"""Offline tests: fake credentials only; no browser or live Slack access."""

from unittest.mock import patch

import httpx
import pytest

from slack_mcp.edge_auth_probe import probe_credentials

TOKEN = "xoxc-fake-test-token"
COOKIE = "xoxd-fake%2Btest%3D"
USER = "U_TEST"
WORKSPACE = "example.slack.com"


def run_probe(response=None, error=None):
    with patch("slack_mcp.edge_auth_probe.httpx.Client") as client_class:
        post = client_class.return_value.__enter__.return_value.post
        if error:
            post.side_effect = error
        else:
            post.return_value = response
        result = probe_credentials(TOKEN, COOKIE, USER, WORKSPACE)
        client_class.assert_called_once_with(timeout=15.0, follow_redirects=False)
        post.assert_called_once_with(
            "https://slack.com/api/auth.test",
            headers={"Authorization": f"Bearer {TOKEN}"},
            cookies={"d": COOKIE},
        )
        assert TOKEN not in str(result)
        assert COOKIE not in str(result)
        return result


def test_verified_identity_and_raw_cookie():
    result = run_probe(httpx.Response(200, json={
        "ok": True, "user_id": USER, "url": f"https://{WORKSPACE}/",
    }))
    assert result == {
        "status": "verified", "http_status": 200, "ok": True,
        "user_matches": True, "workspace_matches": True,
    }


@pytest.mark.parametrize("user,url", [
    ("OTHER_USER", f"https://{WORKSPACE}/"),
    (USER, "https://other.slack.com/"),
    (USER, ""),
])
def test_identity_mismatch(user, url):
    result = run_probe(httpx.Response(200, json={"ok": True, "user_id": user, "url": url}))
    assert result["status"] == "identity_mismatch"


def test_invalid_auth():
    assert run_probe(httpx.Response(200, json={"ok": False, "error": "invalid_auth"})) == {
        "status": "auth_failed", "error": "invalid_auth",
    }


def test_error_response_cannot_leak_credentials():
    result = run_probe(httpx.Response(200, json={"ok": False, "error": TOKEN + COOKIE}))
    assert result["error"] == "unclassified"


def test_exception_cannot_leak_credentials():
    assert run_probe(error=httpx.ConnectError(TOKEN + COOKIE)) == {
        "status": "probe_failed", "error_type": "ConnectError",
    }


def test_redirect_not_followed():
    assert run_probe(httpx.Response(302)) == {"status": "http_error", "http_status": 302}


def test_invalid_json():
    assert run_probe(httpx.Response(200, text=TOKEN + COOKIE))["status"] == "probe_failed"


@pytest.mark.parametrize("token,cookie,status", [
    ("wrong", COOKIE, "invalid_token_format"),
    (TOKEN, "wrong", "invalid_cookie_format"),
    (TOKEN + "\n", COOKIE, "invalid_token_format"),
    (TOKEN, COOKIE + "\n", "invalid_cookie_format"),
])
def test_bad_inputs_make_no_request(token, cookie, status):
    with patch("slack_mcp.edge_auth_probe.httpx.Client") as client:
        assert probe_credentials(token, cookie, USER, WORKSPACE) == {"status": status}
        client.assert_not_called()
