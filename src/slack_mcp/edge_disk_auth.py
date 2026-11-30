"""Read only current, exact Slack localStorage records from active Edge."""

import argparse
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import subprocess
from pathlib import Path

from slack_mcp.edge_auth_probe import probe_credentials

from slack_mcp.auth import AuthenticationError


def _decode_chromium_string(value: bytes) -> str:
    if value[:1] == b"\x01":
        return value[1:].decode("latin-1")
    if value[:1] == b"\x00":
        return value[1:].decode("utf-16-le")
    raise AuthenticationError("Slack localStorage value has an unrecognized encoding; encryption is not established.")


def read_slack_tokens(profile: Path, workspace: str) -> tuple[list[str], dict]:
    """Use CURRENT/manifest membership, latest sequence, and tombstones; no stale scan."""
    if not workspace.endswith(".slack.com") or any(c in workspace for c in "/:@?#"):
        raise AuthenticationError("Expected workspace must be a Slack hostname.")
    if any(os.environ.get(name) for name in ("DEBUG", "PWDEBUG", "PLAYWRIGHT_TRACE_DIR")):
        raise AuthenticationError("Disk extraction refuses debug/trace logging to protect credentials.")
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except ImportError:
        pass
    try:
        from ccl_chromium_reader.storage_formats import ccl_leveldb
    except ImportError:
        raise AuthenticationError("The approved local read-only LevelDB reader is not installed.") from None
    directory = profile / "Local Storage" / "leveldb"
    logger = logging.getLogger(ccl_leveldb.__name__)
    was_disabled = logger.disabled
    logger.disabled = True  # Parser warning text may contain raw data. Emit only our safe statuses.
    try:
        current = (directory / "CURRENT").read_text().strip()
        if not re.fullmatch(r"MANIFEST-[0-9]{6,}", current):
            raise AuthenticationError("Unrecognized CURRENT manifest filename; no alternate file scanning attempted.")
        manifest_path = directory / current
        manifest_signature = (manifest_path.stat().st_size, manifest_path.stat().st_mtime_ns)
        manifest = ccl_leveldb.ManifestFile(manifest_path)
        try:
            tables = set()
            log_number = None
            previous_log = 0
            for edit in manifest:
                for deleted in edit.deleted_files:
                    tables.discard(deleted.file_no)
                for added in edit.new_files:
                    tables.add(added.file_no)
                if edit.log_number is not None:
                    log_number = edit.log_number
                if edit.prev_log_number is not None:
                    previous_log = edit.prev_log_number
            if manifest.damage:
                raise AuthenticationError("Manifest parsing was partial; no current-token conclusion.")
        finally:
            manifest.close()
        if log_number is None:
            raise AuthenticationError("Manifest did not identify the active log; no historical-token scan attempted.")

        files = []
        for path in directory.iterdir():
            if not re.fullmatch(r"[0-9]{6,}\.(ldb|sst|log)", path.name):
                continue
            number = int(path.stem, 10)
            if ((path.suffix in (".ldb", ".sst") and number in tables) or
                    (path.suffix == ".log" and (number >= log_number or number == previous_log))):
                files.append(path)
        missing_tables = tables - {int(path.stem, 10) for path in files if path.suffix != ".log"}
        if missing_tables:
            raise AuthenticationError("Active tables changed or are missing; no complete-read conclusion.")
        if not any(path.suffix == ".log" for path in files):
            raise AuthenticationError("Active log is missing; no complete-read conclusion.")
        snapshot = {path: (path.stat().st_size, path.stat().st_mtime_ns) for path in files}
        key_prefixes = {b"_https://" + host.encode("ascii") + b"\x00"
                        for host in ("app.slack.com", workspace)}
        script_keys = {b"\x01localConfig_v2", b"\x00" + "localConfig_v2".encode("utf-16-le")}
        latest = None
        matched_records = 0
        slack_origin_records = 0
        for path in sorted(files):
            reader = ccl_leveldb.LogFile(path) if path.suffix == ".log" else ccl_leveldb.LdbFile(path)
            try:
                for record in reader:
                    # Filter raw keys BEFORE decoding any value. Never decode other sites.
                    prefix = next((p for p in key_prefixes if record.user_key.startswith(p)), None)
                    if prefix is None:
                        continue
                    slack_origin_records += 1
                    if record.user_key[len(prefix):] not in script_keys:
                        continue
                    matched_records += 1
                    if latest is None or record.seq > latest.seq:
                        latest = record
                    elif record.seq == latest.seq and (record.state != latest.state or record.value != latest.value):
                        raise AuthenticationError("Conflicting Slack records at the same sequence; no token selected.")
                if reader.damage:
                    raise AuthenticationError("Active LevelDB parsing was partial; no current-token conclusion.")
            finally:
                reader.close()
        if ((directory / "CURRENT").read_text().strip() != current or
            (manifest_path.stat().st_size, manifest_path.stat().st_mtime_ns) != manifest_signature or any(
            (path.stat().st_size, path.stat().st_mtime_ns) != signature for path, signature in snapshot.items()
        )):
            raise AuthenticationError("Active LevelDB changed during the read; retry without closing Edge.")
        metadata = {
            "active_files_read": len(files), "slack_origin_records": slack_origin_records,
            "exact_config_records": matched_records, "current_record_selected": latest is not None,
        }
        if latest is None:
            raise AuthenticationError("No exact Slack localConfig_v2 record found in active files; format and encryption remain unproven.")
        if latest.state != ccl_leveldb.KeyState.Live:
            raise AuthenticationError("Newest Slack localConfig_v2 record is deleted; no historical token selected.")
        text = _decode_chromium_string(latest.value)
        if not isinstance(json.loads(text), dict):
            raise AuthenticationError("Slack config is not a JSON object; no token selected.")
        tokens = list(dict.fromkeys(re.findall(r"xoxc-[A-Za-z0-9-]+", text)))
        metadata.update({"plaintext_json": True, "candidate_count": len(tokens), "auth_test_performed": False})
        return tokens, metadata
    except AuthenticationError:
        raise
    except PermissionError:
        raise AuthenticationError("macOS denied active Edge localStorage access for this host app.") from None
    except Exception as error:
        raise AuthenticationError(f"Scoped Slack LevelDB read failed ({type(error).__name__}); no token values emitted.") from None
    finally:
        logger.disabled = was_disabled


def decrypt_slack_cookie(encrypted: bytes, password: bytes, schema_version: int) -> str:
    """Chromium macOS v10 AES-CBC, including schema-24 domain binding."""
    if encrypted[:3] != b"v10" or schema_version not in (23, 24):
        raise AuthenticationError("Unsupported Edge cookie format/schema; no alternate decryption attempted.")
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives.padding import PKCS7

        key = hashlib.pbkdf2_hmac("sha1", password, b"saltysalt", 1003, dklen=16)
        decryptor = Cipher(algorithms.AES(key), modes.CBC(b" " * 16)).decryptor()
        padded = decryptor.update(encrypted[3:]) + decryptor.finalize()
        unpadder = PKCS7(128).unpadder()
        value = unpadder.update(padded) + unpadder.finalize()
        if schema_version == 24:
            digest = hashlib.sha256(b".slack.com").digest()
            if not hmac.compare_digest(value[:32], digest):
                raise AuthenticationError("Slack cookie domain-hash verification failed; no value used.")
            value = value[32:]
        cookie = value.decode("ascii")
        if not re.fullmatch(r"xoxd-[A-Za-z0-9%/+=_-]+", cookie):
            raise AuthenticationError("Decrypted Slack cookie format did not match; no value used.")
        return cookie
    except AuthenticationError:
        raise
    except Exception as error:
        raise AuthenticationError(f"Slack cookie decryption failed ({type(error).__name__}); values redacted.") from None


def read_slack_cookie(profile: Path, *, allow_keychain: bool = False) -> tuple[str, dict]:
    """Read one exact d row; request one existing Keychain item only with opt-in."""
    try:
        path = profile / "Cookies"
        with path.open("rb"):
            pass
        connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
        try:
            connection.execute("PRAGMA query_only=ON")
            rows = connection.execute(
                "SELECT value, encrypted_value, top_frame_site_key FROM cookies "
                "WHERE host_key = '.slack.com' AND name = 'd' AND path = '/'"
            ).fetchall()
            schema_version = int(connection.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()[0])
        finally:
            connection.close()
        if len(rows) != 1 or rows[0][2] != "":
            raise AuthenticationError("Expected exactly one unpartitioned Slack d cookie; no cookie selected.")
        plaintext, encrypted, _ = rows[0]
        if plaintext and encrypted:
            raise AuthenticationError("Slack cookie has both plaintext and encrypted values; no value selected.")
        if plaintext:
            if not re.fullmatch(r"xoxd-[A-Za-z0-9%/+=_-]+", plaintext):
                raise AuthenticationError("Slack plaintext cookie format did not match.")
            return plaintext, {"encrypted": False, "schema_version": schema_version, "keychain_requested": False}
        if encrypted[:3] != b"v10" or schema_version not in (23, 24):
            raise AuthenticationError("Unsupported Edge cookie format/schema; Keychain was not requested.")
        if not allow_keychain:
            raise AuthenticationError("Slack d cookie is encrypted; explicit Keychain-read approval is required.")
        result = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", "Microsoft Edge Safe Storage", "-w"],
            capture_output=True, timeout=90,
        )
        if result.returncode != 0 or not result.stdout:
            raise AuthenticationError("Microsoft Edge Safe Storage read was denied or unavailable; no store changes attempted.")
        password = result.stdout.rstrip(b"\r\n")
        cookie = decrypt_slack_cookie(encrypted, password, schema_version)
        return cookie, {
            "encrypted": True, "encryption_format": "v10", "schema_version": schema_version,
            "domain_hash_verified": schema_version == 24, "keychain_requested": True,
        }
    except AuthenticationError:
        raise
    except PermissionError:
        raise AuthenticationError("macOS denied Edge cookie-store access for this host app.") from None
    except Exception as error:
        raise AuthenticationError(f"Scoped Slack cookie read failed ({type(error).__name__}); raw errors omitted.") from None


def acquire_disk_credentials(
    profile: Path, expected_user: str, workspace: str, *, allow_keychain: bool = False,
) -> tuple[str, str, dict]:
    """Acquire from active Edge with no launch or saving; validate identity externally."""
    if not expected_user:
        raise AuthenticationError("Expected Slack user ID is required before credential acquisition.")
    tokens, metadata = read_slack_tokens(profile, workspace)
    if not tokens:
        raise AuthenticationError("Current Slack config contains no xoxc candidates; Keychain was not requested.")
    cookie, cookie_metadata = read_slack_cookie(profile, allow_keychain=allow_keychain)
    matched = []
    for token in tokens:
        result = probe_credentials(token, cookie, expected_user, workspace)
        if result["status"] == "verified":
            matched.append(token)
        elif result["status"] == "probe_failed":
            raise AuthenticationError("Slack validation transport/response failed; identity matching is incomplete.")
    if len(matched) != 1:
        raise AuthenticationError(f"External auth.test verified {len(matched)} matching candidates; no unique pair selected.")
    return matched[0], cookie, {
        "token": {**metadata, "auth_test_performed": True}, "cookie": cookie_metadata, "candidates_checked": len(tokens),
        "user_matches": True, "workspace_matches": True,
        "browser_launched": False, "credentials_saved": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Scoped active-Edge credential test. No browser launch or credential saving.")
    parser.add_argument("--edge-profile", type=Path, required=True)
    parser.add_argument("--expected-user", required=True)
    parser.add_argument("--expected-workspace", required=True)
    parser.add_argument("--allow-keychain-read", action="store_true", help="Explicitly approve reading the one Microsoft Edge Safe Storage item")
    args = parser.parse_args()
    if not args.edge_profile.is_absolute():
        parser.error("--edge-profile must be absolute")
    try:
        _, _, metadata = acquire_disk_credentials(
            args.edge_profile, args.expected_user, args.expected_workspace, allow_keychain=args.allow_keychain_read,
        )
    except AuthenticationError as error:
        print("EDGE_DISK_AUTH " + json.dumps({"status": "blocked", "reason": str(error)}))
        return 1
    print("EDGE_DISK_AUTH " + json.dumps({"status": "verified", **metadata}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
