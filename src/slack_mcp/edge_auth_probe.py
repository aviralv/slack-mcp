"""Manual, read-only Edge credential replay test; never saves credentials."""

import argparse
import getpass
import json
import re
import sys
import warnings
from urllib.parse import urlsplit

import httpx


def probe_credentials(
    token: str, cookie: str, expected_user: str, expected_workspace: str,
) -> dict:
    """Validate a manually supplied pair using only Slack auth.test."""
    if not re.fullmatch(r"xoxc-[A-Za-z0-9-]+", token):
        return {"status": "invalid_token_format"}
    if not re.fullmatch(r"xoxd-[A-Za-z0-9%/+=_-]+", cookie):
        return {"status": "invalid_cookie_format"}

    try:
        with httpx.Client(timeout=15.0, follow_redirects=False) as client:
            response = client.post(
                "https://slack.com/api/auth.test",
                headers={"Authorization": f"Bearer {token}"},
                cookies={"d": cookie},
            )
        if response.status_code != 200:
            return {"status": "http_error", "http_status": response.status_code}
        data = response.json()
        if not isinstance(data, dict):
            return {"status": "unexpected_response"}
        if data.get("ok") is not True:
            error = data.get("error")
            return {
                "status": "auth_failed",
                "error": error if isinstance(error, str) and re.fullmatch(r"[a-z_]+", error)
                else "unclassified",
            }
        user_matches = data.get("user_id") == expected_user
        workspace_matches = urlsplit(data.get("url", "")).hostname == expected_workspace
        return {
            "status": "verified" if user_matches and workspace_matches else "identity_mismatch",
            "http_status": response.status_code,
            "ok": True,
            "user_matches": user_matches,
            "workspace_matches": workspace_matches,
        }
    except Exception as error:
        # Exception messages and response bodies may contain credentials. Do not emit them.
        return {"status": "probe_failed", "error_type": type(error).__name__}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-user", required=True)
    parser.add_argument("--expected-workspace", required=True, help="Workspace hostname, e.g. example.slack.com")
    args = parser.parse_args()
    if not sys.stdin.isatty():
        print("EDGE_PROBE: a local interactive terminal is required; no piped credentials")
        return 1
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except ImportError:
        pass
    print("Read-only auth.test. Inputs are hidden; credentials will not be saved.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            token = getpass.getpass("Edge Slack xoxc token (hidden): ")
            cookie = getpass.getpass("Edge Slack d cookie, raw/URL-encoded (hidden): ")
    except getpass.GetPassWarning:
        print("EDGE_PROBE: hidden input unavailable; stopped without accepting credentials")
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nEDGE_PROBE: cancelled")
        return 1
    result = probe_credentials(token, cookie, args.expected_user, args.expected_workspace)
    print("EDGE_PROBE " + json.dumps(result, sort_keys=True))
    return 0 if result.get("status") == "verified" else 1


if __name__ == "__main__":
    raise SystemExit(main())
