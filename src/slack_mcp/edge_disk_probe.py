"""Read-only access/format probe for active Edge; no browser launch or secrets."""

import argparse
import json
import os
import sqlite3
from pathlib import Path


def probe_profile(profile: Path) -> dict:
    """Check only Slack cookie metadata and LevelDB file access, not credentials."""
    result = {"credentials_saved": False, "keychain_requested": False, "cookies": {}}
    for relative in ("Cookies", "Network/Cookies"):
        path = profile / relative
        try:
            # Distinguish filesystem denial from SQLite's generic open failure.
            with path.open("rb"):
                pass
            connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
            try:
                connection.execute("PRAGMA query_only=ON")
                rows = connection.execute(
                    "SELECT length(value) > 0, length(encrypted_value) > 0, "
                    "hex(substr(encrypted_value, 1, 3)), path FROM cookies "
                    "WHERE host_key = '.slack.com' AND name = 'd'"
                ).fetchall()
                # Only emit booleans and known encryption-format markers, never values.
                result["cookies"][relative] = {
                    "status": "readable", "matching_d_rows": len(rows),
                    "plaintext_present": any(row[0] for row in rows),
                    "encrypted_present": any(row[1] for row in rows),
                    "known_encryption_formats": sorted({
                        bytes.fromhex(row[2]).decode("ascii") for row in rows
                        if row[2] in ("763130", "763131", "763230")
                    }),
                    "root_cookie_rows": sum(row[3] == "/" for row in rows),
                }
            finally:
                connection.close()
        except FileNotFoundError:
            result["cookies"][relative] = {"status": "missing"}
        except PermissionError as error:
            result["cookies"][relative] = {"status": "permission_denied", "errno": error.errno}
        except Exception as error:
            result["cookies"][relative] = {"status": "blocked", "error_type": type(error).__name__}

    try:
        directory = profile / "Local Storage" / "leveldb"
        with os.scandir(directory) as entries:
            files = [Path(entry.path) for entry in entries if entry.name.endswith((".log", ".ldb", ".sst"))]
        opened = 0
        for path in files:
            # Test read access only; do not scan other origins or dump database contents.
            with path.open("rb"):
                pass
            opened += 1
        result["local_storage"] = {
            "status": "readable", "database_files_openable": opened,
            "slack_token_extraction_tested": False,
        }
    except FileNotFoundError:
        result["local_storage"] = {"status": "missing"}
    except PermissionError as error:
        result["local_storage"] = {"status": "permission_denied", "errno": error.errno}
    except Exception as error:
        result["local_storage"] = {"status": "blocked", "error_type": type(error).__name__}
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--edge-profile", type=Path, required=True, help="Exact Profile Path from edge://version")
    parser.add_argument("--inspect-slack-token", action="store_true", help="Read only the current Slack localConfig_v2 record; emit counts, never values")
    parser.add_argument("--expected-workspace", help="Slack workspace hostname; required for token inspection")
    args = parser.parse_args()
    if not args.edge_profile.is_absolute():
        parser.error("--edge-profile must be absolute")
    if args.inspect_slack_token and not args.expected_workspace:
        parser.error("--inspect-slack-token requires --expected-workspace")
    result = probe_profile(args.edge_profile)
    if args.inspect_slack_token:
        from slack_mcp.auth import AuthenticationError
        from slack_mcp.edge_disk_auth import read_slack_tokens
        try:
            _, metadata = read_slack_tokens(args.edge_profile, args.expected_workspace)
            result["slack_token"] = {"status": "readable", **metadata}
        except AuthenticationError as error:
            result["slack_token"] = {"status": "blocked", "reason": str(error)}
    print("EDGE_DISK_PROBE " + json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
