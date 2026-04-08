"""Slack token management — read from file, re-extract from Firefox on failure."""

import json
import os
import re
import shutil
import sqlite3
from pathlib import Path


XOXC_RE = re.compile(r"xoxc-[A-Za-z0-9-]+")


class AuthenticationError(Exception):
    pass


class TokenManager:
    """Manages Slack xoxc token + d cookie credentials."""

    def __init__(self, token_path: Path, firefox_profile_base: Path):
        self._token_path = token_path
        self._firefox_profile_base = firefox_profile_base
        self._xoxc_token: str | None = None
        self._d_cookie: str | None = None

    def get_credentials(self) -> tuple[str, str]:
        """Return (xoxc_token, d_cookie). Loads from file if not cached."""
        if self._xoxc_token and self._d_cookie:
            return self._xoxc_token, self._d_cookie
        self._load_from_file()
        return self._xoxc_token, self._d_cookie

    def invalidate(self):
        """Clear cached credentials, forcing reload on next access."""
        self._xoxc_token = None
        self._d_cookie = None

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

        self._xoxc_token = xoxc
        self._d_cookie = d_cookie
        self._save_to_file()
        return xoxc, d_cookie

    def ensure_authenticated(self):
        """Load credentials, extracting from Firefox if no token file exists."""
        if self._token_path.exists():
            self._load_from_file()
        else:
            self.refresh_from_firefox()

    def _load_from_file(self):
        if not self._token_path.exists():
            raise AuthenticationError(
                f"Token file not found: {self._token_path}\n"
                "Run: slack-mcp-auth"
            )
        data = json.loads(self._token_path.read_text())
        self._xoxc_token = data.get("xoxc_token")
        self._d_cookie = data.get("d_cookie")
        if not self._xoxc_token or not self._d_cookie:
            raise AuthenticationError(
                f"Token file missing xoxc_token or d_cookie: {self._token_path}\n"
                "Run: slack-mcp-auth"
            )

    def _save_to_file(self):
        self._token_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "xoxc_token": self._xoxc_token,
            "d_cookie": self._d_cookie,
            "source": "firefox-localstorage",
            "note": "xoxc requires d cookie (raw/URL-encoded) for all API calls",
        }
        self._token_path.write_text(json.dumps(payload, indent=2))
        os.chmod(self._token_path, 0o600)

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

        tmp = Path("/tmp/slack_mcp_ls.sqlite")
        self._copy_sqlite(db_file, tmp)

        try:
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
            self._cleanup_tmp(tmp)

    def _extract_d_cookie(self, profile: Path) -> str | None:
        cookie_src = profile / "cookies.sqlite"
        if not cookie_src.exists():
            return None

        tmp = Path("/tmp/slack_mcp_cookies.sqlite")
        self._copy_sqlite(cookie_src, tmp)

        try:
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
            self._cleanup_tmp(tmp)

    @staticmethod
    def _cleanup_tmp(path: Path):
        """Remove a temp SQLite file and its WAL/SHM companions."""
        for suffix in ["", "-wal", "-shm"]:
            p = path.parent / (path.name + suffix)
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass


def main():
    """CLI entry point: extract Slack tokens from Firefox and save to disk."""
    import argparse

    parser = argparse.ArgumentParser(
        description="Extract Slack tokens from Firefox browser"
    )
    parser.add_argument(
        "--token-path",
        default=str(Path.home() / ".claude" / "tokens" / "slack-token.json"),
        help="Where to save the token file",
    )
    parser.add_argument(
        "--firefox-profiles",
        default=str(Path.home() / "Library" / "Application Support" / "Firefox" / "Profiles"),
        help="Firefox profiles base directory",
    )
    args = parser.parse_args()

    mgr = TokenManager(Path(args.token_path), Path(args.firefox_profiles))
    try:
        xoxc, d_cookie = mgr.refresh_from_firefox()
        print(f"Extracted and saved to {args.token_path}")
        print(f"  xoxc token: {xoxc[:40]}...")
        print(f"  d cookie:   {d_cookie[:40]}...")

        # Quick validation
        try:
            import httpx
            r = httpx.post(
                "https://slack.com/api/auth.test",
                headers={"Authorization": f"Bearer {xoxc}"},
                cookies={"d": d_cookie},
            )
            data = r.json()
            if data.get("ok"):
                print(f"  Validated: user={data['user']}, team={data['team']}")
            else:
                print(f"  Warning: auth.test returned {data.get('error')}")
        except Exception as e:
            print(f"  Skipped validation: {e}")

    except AuthenticationError as e:
        print(f"Error: {e}")
        raise SystemExit(1)
