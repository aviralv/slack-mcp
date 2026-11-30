"""Slack credentials with Edge-first acquisition and retained Firefox fallback."""

import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
from pathlib import Path


XOXC_RE = re.compile(r"xoxc-[A-Za-z0-9-]+")


class AuthenticationError(Exception):
    pass


class TokenManager:
    """Manages Slack xoxc token + d cookie credentials."""

    def __init__(
        self, token_path: Path, firefox_profile_base: Path, *,
        auth_sources: tuple[str, ...] = ("edge", "firefox"),
        edge_profile_path: Path | None = None,
        expected_user_id: str | None = None,
        expected_workspace: str | None = None,
        edge_keychain_access: bool = False,
    ):
        if not auth_sources or any(source not in ("edge", "firefox") for source in auth_sources):
            raise ValueError("auth_sources must contain edge and/or firefox")
        self._refresh_lock = threading.RLock()
        self._token_path = token_path
        self._firefox_profile_base = firefox_profile_base
        self._auth_sources = auth_sources
        self._edge_profile_path = edge_profile_path
        self._expected_user_id = expected_user_id
        self._expected_workspace = expected_workspace
        self._edge_keychain_access = edge_keychain_access
        self._xoxc_token: str | None = None
        self._d_cookie: str | None = None

    def get_credentials(self) -> tuple[str, str]:
        """Return (xoxc_token, d_cookie). Loads from file if not cached."""
        with self._refresh_lock:
            if self._xoxc_token and self._d_cookie:
                return self._xoxc_token, self._d_cookie
            self._load_from_file()
            return self._xoxc_token, self._d_cookie

    def invalidate(self):
        """Clear cached credentials, forcing reload on next access."""
        with self._refresh_lock:
            self._xoxc_token = None
            self._d_cookie = None

    def refresh(self) -> tuple[str, str]:
        """Serialize configured-source acquisition. Never emit raw provider exceptions."""
        with self._refresh_lock:
            return self._refresh_locked()

    def refresh_after_failure(self, failed: tuple[str, str]) -> tuple[str, str]:
        """Reuse another request's refreshed pair, or refresh under the same lock."""
        with self._refresh_lock:
            current = (self._xoxc_token, self._d_cookie)
            if all(current) and current != failed:
                return current
            return self._refresh_locked()

    def _refresh_locked(self) -> tuple[str, str]:
        self.invalidate()
        failures = []
        for source in self._auth_sources:
            try:
                pair = self.refresh_from_edge() if source == "edge" else self.refresh_from_firefox()
                self._xoxc_token, self._d_cookie = pair
                return pair
            except AuthenticationError as error:
                failures.append(f"{source}: {error}")
            except Exception as error:
                failures.append(f"{source}: acquisition failed ({type(error).__name__})")
            self.invalidate()
        raise AuthenticationError("No credential source succeeded. " + "; ".join(failures))

    def refresh_from_edge(self) -> tuple[str, str]:
        """Acquire from the explicit Edge profile, verifying identity before saving."""
        if not self._edge_profile_path or not self._expected_user_id or not self._expected_workspace:
            raise AuthenticationError(
                "Configure edge_profile_path, expected_user_id, and expected_workspace; "
                "choose the Profile Path from edge://version."
            )
        from slack_mcp.edge_disk_auth import acquire_disk_credentials

        token, cookie, _ = acquire_disk_credentials(
            self._edge_profile_path, self._expected_user_id, self._expected_workspace,
            allow_keychain=self._edge_keychain_access,
        )
        self._xoxc_token, self._d_cookie = token, cookie
        self._save_to_file(source="edge-localstorage")
        return token, cookie

    def refresh_from_firefox(self) -> tuple[str, str]:
        """Re-extract credentials from Firefox and save to file."""
        profile = self._find_slack_profile()
        if not profile:
            raise AuthenticationError(
                "No Firefox profile with Slack localStorage found. "
                "Open app.slack.com in Firefox, then retry."
            )

        xoxc = self._extract_xoxc_token(profile)
        if not xoxc:
            raise AuthenticationError(
                "No xoxc- token found in Firefox localStorage. "
                "Open app.slack.com in Firefox and sign in."
            )

        d_cookie = self._extract_d_cookie(profile)
        if not d_cookie:
            raise AuthenticationError(
                "No d cookie found in Firefox cookies.sqlite. "
                "Open app.slack.com in Firefox and sign in."
            )

        self._validate_expected_identity(xoxc, d_cookie)
        self._xoxc_token = xoxc
        self._d_cookie = d_cookie
        self._save_to_file()
        return xoxc, d_cookie

    def ensure_authenticated(self):
        """Load cached credentials, acquiring from configured sources if absent."""
        with self._refresh_lock:
            if self._token_path.exists():
                try:
                    self._load_from_file()
                    return
                except AuthenticationError:
                    pass
            self.refresh()

    def _validate_expected_identity(self, token: str, cookie: str):
        if not self._expected_user_id and not self._expected_workspace:
            return  # Preserve legacy Firefox-only behavior without an identity pin.
        if not self._expected_user_id or not self._expected_workspace:
            raise AuthenticationError("Both expected_user_id and expected_workspace are required for identity pinning.")
        from slack_mcp.edge_auth_probe import probe_credentials

        result = probe_credentials(token, cookie, self._expected_user_id, self._expected_workspace)
        if result.get("status") != "verified":
            raise AuthenticationError(
                f"Credentials did not verify the configured Slack user and workspace ({result['status']}); no pair cached or saved."
            )

    def _load_from_file(self):
        if not self._token_path.exists():
            raise AuthenticationError(
                f"Token file not found: {self._token_path}\n"
                "Run: slack-mcp-auth"
            )
        data = json.loads(self._token_path.read_text())
        token, cookie = data.get("xoxc_token"), data.get("d_cookie")
        if not token or not cookie:
            raise AuthenticationError(
                f"Token file missing xoxc_token or d_cookie: {self._token_path}\n"
                "Run: slack-mcp-auth"
            )
        self._validate_expected_identity(token, cookie)
        self._xoxc_token, self._d_cookie = token, cookie

    def _save_to_file(self, source: str = "firefox-localstorage"):
        self._token_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "xoxc_token": self._xoxc_token,
            "d_cookie": self._d_cookie,
            "source": source,
            "note": "xoxc requires d cookie (raw/URL-encoded) for all API calls",
        }
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=self._token_path.parent, delete=False) as file:
                tmp = Path(file.name)
                os.fchmod(file.fileno(), 0o600)
                json.dump(payload, file, indent=2)
            os.replace(tmp, self._token_path)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

    # --- Firefox extraction ---

    def _find_slack_profile(self) -> Path | None:
        if not self._firefox_profile_base.exists():
            return None
        for p in self._firefox_profile_base.iterdir():
            slack_ls = p / "storage" / "default" / "https+++app.slack.com" / "ls"
            if slack_ls.exists():
                return p
        return None

    def _copy_sqlite(self, src: Path, dst: Path):
        shutil.copy2(src, dst)
        for ext in ["-wal", "-shm"]:
            wal = src.parent / (src.name + ext)
            if wal.exists():
                shutil.copy2(wal, dst.parent / (dst.name + ext))

    def _extract_xoxc_token(self, profile: Path) -> str | None:
        ls_dir = profile / "storage" / "default" / "https+++app.slack.com" / "ls"
        db_file = next((f for f in ls_dir.iterdir() if f.suffix == ".sqlite"), None)
        if not db_file:
            return None

        temp_dir = tempfile.TemporaryDirectory(prefix="slack_mcp_ls-")
        tmp = Path(temp_dir.name) / "localstorage.sqlite"
        try:
            self._copy_sqlite(db_file, tmp)
            conn = sqlite3.connect(str(tmp))
            try:
                rows = conn.execute("SELECT key, value, compression_type FROM data").fetchall()
            finally:
                conn.close()

            tokens = []
            for _key, value, comp_type in rows:
                val_bytes = value if isinstance(value, bytes) else value.encode("utf-8")
                if comp_type == 1:
                    try:
                        import snappy
                    except ImportError:
                        raise RuntimeError(
                            "Firefox localStorage is snappy-compressed but python-snappy "
                            "is not installed. Install it: pip install python-snappy"
                        )
                    val_bytes = snappy.decompress(val_bytes)
                text = val_bytes.decode("utf-8", errors="replace")
                tokens.extend(XOXC_RE.findall(text))

            return max(tokens, key=len) if tokens else None
        finally:
            temp_dir.cleanup()

    def _extract_d_cookie(self, profile: Path) -> str | None:
        cookie_src = profile / "cookies.sqlite"
        if not cookie_src.exists():
            return None

        temp_dir = tempfile.TemporaryDirectory(prefix="slack_mcp_cookies-")
        tmp = Path(temp_dir.name) / "cookies.sqlite"
        try:
            self._copy_sqlite(cookie_src, tmp)
            conn = sqlite3.connect(str(tmp))
            try:
                rows = conn.execute(
                    "SELECT value FROM moz_cookies "
                    "WHERE host = '.slack.com' AND name = 'd'"
                ).fetchall()
            finally:
                conn.close()

            if not rows:
                return None
            return rows[0][0]
        finally:
            temp_dir.cleanup()


def main():
    """Acquire and save credentials. Edge-first by default; Firefox stays available."""
    import argparse
    from slack_mcp.config import SlackConfig

    config = SlackConfig()
    parser = argparse.ArgumentParser(description="Extract Slack credentials from Edge or Firefox")
    parser.add_argument("--source", choices=("auto", "edge", "firefox"), default="auto")
    parser.add_argument("--token-path", type=Path, default=config.token_path)
    parser.add_argument("--firefox-profiles", type=Path, default=config.firefox_profile_base)
    parser.add_argument("--edge-profile", type=Path, default=config.edge_profile_path,
                        help="Exact Profile Path from edge://version; no profile auto-selection")
    parser.add_argument("--expected-user", default=config.expected_user_id, help="Expected Slack user ID")
    parser.add_argument("--expected-workspace", default=config.expected_workspace, help="Slack workspace hostname")
    parser.add_argument("--allow-keychain-read", action="store_true", default=config.edge_keychain_access,
                        help="Approve reading the one Microsoft Edge Safe Storage item for Slack cookie decryption")
    args = parser.parse_args()
    mgr = TokenManager(
        args.token_path, args.firefox_profiles,
        auth_sources=config.auth_sources if args.source == "auto" else (args.source,),
        edge_profile_path=args.edge_profile, expected_user_id=args.expected_user,
        expected_workspace=args.expected_workspace, edge_keychain_access=args.allow_keychain_read,
    )
    try:
        mgr.refresh()
        print(f"Credentials saved to {args.token_path}; values are redacted.")
    except AuthenticationError as error:
        print(f"Error: {error}")
        raise SystemExit(1)
