"""Synthetic LevelDB fixtures only; no real profiles or credential values."""

import json
import sqlite3
import struct
from pathlib import Path
from unittest.mock import patch

import pytest

from slack_mcp.auth import AuthenticationError
from slack_mcp.edge_disk_auth import (
    acquire_disk_credentials, decrypt_slack_cookie, read_slack_cookie, read_slack_tokens,
)

pytest.importorskip("ccl_chromium_reader")


KEY = b"_https://app.slack.com\x00\x01localConfig_v2"
FAKE_CONFIG = b'\x01{"token":"xoxc-fake-one", "other":"xoxc-fake-two"}'


def varint(value):
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def log_block(data):
    # The third-party raw reader does not validate log CRCs; auth.test remains
    # the authority for any credentials later used. Fixtures test framing only.
    return struct.pack("<IHB", 0, len(data), 1) + data


def write_log(path, entries):
    data = bytearray(struct.pack("<QI", 100, len(entries)))
    for state, key, value in entries:
        data.extend(bytes([state]) + varint(len(key)) + key)
        if state:
            data.extend(varint(len(value)) + value)
    path.write_bytes(log_block(data))


def make_profile(tmp_path, entries):
    profile = tmp_path / "Default"
    directory = profile / "Local Storage" / "leveldb"
    directory.mkdir(parents=True)
    (directory / "CURRENT").write_text("MANIFEST-000001\n")
    (directory / "MANIFEST-000001").write_bytes(log_block(bytes([2, 2, 4, 100])))
    write_log(directory / "000002.log", entries)
    return profile


def test_exact_slack_record_plaintext_and_other_origins_not_decoded(tmp_path):
    profile = make_profile(tmp_path, [
        (1, b"_https://other.com\x00\x01localConfig_v2", b"\xffunrelated-secret"),
        (1, KEY, FAKE_CONFIG),
    ])
    tokens, metadata = read_slack_tokens(profile, "example.slack.com")
    assert tokens == ["xoxc-fake-one", "xoxc-fake-two"]
    assert metadata["candidate_count"] == 2
    assert metadata["plaintext_json"] is True
    assert metadata["exact_config_records"] == 1
    assert metadata["auth_test_performed"] is False
    assert "xoxc" not in json.dumps(metadata)


def test_latest_sequence_selected_not_longest_historical_token(tmp_path):
    profile = make_profile(tmp_path, [
        (1, KEY, b'\x01{"token":"xoxc-old-much-longer-token"}'),
        (1, KEY, b'\x01{"token":"xoxc-new"}'),
    ])
    tokens, metadata = read_slack_tokens(profile, "example.slack.com")
    assert tokens == ["xoxc-new"]
    assert metadata["exact_config_records"] == 2


def test_newest_tombstone_prevents_historical_token_use(tmp_path):
    profile = make_profile(tmp_path, [(1, KEY, FAKE_CONFIG), (0, KEY, b"")])
    with pytest.raises(AuthenticationError, match="deleted"):
        read_slack_tokens(profile, "example.slack.com")


def test_old_log_not_in_active_manifest_is_ignored(tmp_path):
    profile = make_profile(tmp_path, [(1, KEY, b'\x01{"token":"xoxc-current"}')])
    write_log(profile / "Local Storage/leveldb/000001.log", [(1, KEY, b'\x01{"token":"xoxc-obsolete"}')])
    assert read_slack_tokens(profile, "example.slack.com")[0] == ["xoxc-current"]


def test_utf16_chromium_value(tmp_path):
    value = b"\x00" + '{"token":"xoxc-fake"}'.encode("utf-16-le")
    profile = make_profile(tmp_path, [(1, KEY, value)])
    assert read_slack_tokens(profile, "example.slack.com")[0] == ["xoxc-fake"]


def test_unknown_value_format_does_not_assert_encryption(tmp_path):
    profile = make_profile(tmp_path, [(1, KEY, b"\xffopaque-secret")])
    with pytest.raises(AuthenticationError, match="encryption is not established") as caught:
        read_slack_tokens(profile, "example.slack.com")
    assert "opaque-secret" not in str(caught.value)


def test_no_exact_key_does_not_scan_other_values(tmp_path):
    profile = make_profile(tmp_path, [(1, KEY + b"-other", FAKE_CONFIG)])
    with pytest.raises(AuthenticationError, match="No exact Slack"):
        read_slack_tokens(profile, "example.slack.com")


def test_permission_error_redacted(tmp_path):
    with patch.object(Path, "read_text", side_effect=PermissionError("private-secret")):
        with pytest.raises(AuthenticationError, match="macOS denied") as caught:
            read_slack_tokens(tmp_path, "example.slack.com")
    assert "private-secret" not in str(caught.value)


def test_debug_logging_refused_before_access(tmp_path, monkeypatch):
    monkeypatch.setenv("DEBUG", "pw:protocol")
    with patch.object(Path, "read_text") as read:
        with pytest.raises(AuthenticationError, match="debug/trace"):
            read_slack_tokens(tmp_path, "example.slack.com")
        read.assert_not_called()


def test_database_mutation_causes_retry_not_stale_selection(tmp_path):
    profile = make_profile(tmp_path, [(1, KEY, FAKE_CONFIG)])
    directory = profile / "Local Storage/leveldb"
    from ccl_chromium_reader.storage_formats import ccl_leveldb
    original_iter = ccl_leveldb.LogFile.__iter__
    def changing_iter(reader):
        yield from original_iter(reader)
        with (directory / "000002.log").open("ab") as file:
            file.write(b"\x00")
    with patch.object(ccl_leveldb.LogFile, "__iter__", changing_iter):
        with pytest.raises(AuthenticationError, match="changed during the read"):
            read_slack_tokens(profile, "example.slack.com")


def encrypted_cookie(password, cookie, schema=24, host=b".slack.com"):
    import hashlib
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.padding import PKCS7
    value = cookie.encode("ascii")
    if schema == 24:
        value = hashlib.sha256(host).digest() + value
    padder = PKCS7(128).padder()
    padded = padder.update(value) + padder.finalize()
    key = hashlib.pbkdf2_hmac("sha1", password, b"saltysalt", 1003, dklen=16)
    encryptor = Cipher(algorithms.AES(key), modes.CBC(b" " * 16)).encryptor()
    return b"v10" + encryptor.update(padded) + encryptor.finalize()


@pytest.mark.parametrize("schema", [23, 24])
def test_cookie_decryption_preserves_encoded_value(schema):
    password = b"fake-safe-storage-password"
    cookie = "xoxd-fake%2Bvalue%3D"
    assert decrypt_slack_cookie(encrypted_cookie(password, cookie, schema), password, schema) == cookie


def test_cookie_domain_binding_must_match():
    password = b"fake-password"
    with pytest.raises(AuthenticationError, match="domain-hash"):
        decrypt_slack_cookie(encrypted_cookie(password, "xoxd-fake", host=b".other.com"), password, 24)


def test_wrong_key_errors_are_redacted():
    with pytest.raises(AuthenticationError) as caught:
        decrypt_slack_cookie(encrypted_cookie(b"fake-one", "xoxd-fake"), b"fake-two", 24)
    assert "xoxd-fake" not in str(caught.value)
    assert "fake-two" not in str(caught.value)


def cookie_profile(tmp_path, rows):
    profile = tmp_path / "Default"
    profile.mkdir()
    connection = sqlite3.connect(profile / "Cookies")
    connection.execute("CREATE TABLE cookies(host_key TEXT, name TEXT, path TEXT, value TEXT, encrypted_value BLOB, top_frame_site_key TEXT)")
    connection.execute("CREATE TABLE meta(key TEXT, value TEXT)")
    connection.execute("INSERT INTO meta VALUES ('version', '24')")
    connection.executemany("INSERT INTO cookies VALUES (?, ?, ?, ?, ?, ?)", rows)
    connection.commit()
    connection.close()
    return profile


def test_no_keychain_without_explicit_approval(tmp_path):
    profile = cookie_profile(tmp_path, [(".slack.com", "d", "/", "", encrypted_cookie(b"fake", "xoxd-fake"), "")])
    with patch("slack_mcp.edge_disk_auth.subprocess.run") as security:
        with pytest.raises(AuthenticationError, match="approval is required"):
            read_slack_cookie(profile)
        security.assert_not_called()


def test_only_one_specific_keychain_item_requested_and_cookie_db_unchanged(tmp_path):
    from unittest.mock import Mock
    profile = cookie_profile(tmp_path, [
        (".slack.com", "d", "/", "", encrypted_cookie(b"fake-password", "xoxd-fake%2B"), ""),
        (".other.com", "d", "/", "private-other-value", b"", ""),
    ])
    before = (profile / "Cookies").read_bytes()
    with patch("slack_mcp.edge_disk_auth.subprocess.run", return_value=Mock(returncode=0, stdout=b"fake-password\n")) as security:
        cookie, metadata = read_slack_cookie(profile, allow_keychain=True)
    security.assert_called_once_with(
        ["/usr/bin/security", "find-generic-password", "-s", "Microsoft Edge Safe Storage", "-w"],
        capture_output=True, timeout=90,
    )
    assert cookie == "xoxd-fake%2B"
    assert metadata["domain_hash_verified"] is True
    assert (profile / "Cookies").read_bytes() == before
    assert "fake-password" not in json.dumps(metadata)


def test_keychain_denial_does_not_emit_stderr(tmp_path):
    from unittest.mock import Mock
    profile = cookie_profile(tmp_path, [(".slack.com", "d", "/", "", encrypted_cookie(b"fake", "xoxd-fake"), "")])
    with patch("slack_mcp.edge_disk_auth.subprocess.run", return_value=Mock(returncode=1, stdout=b"", stderr=b"private-error")):
        with pytest.raises(AuthenticationError, match="denied or unavailable") as caught:
            read_slack_cookie(profile, allow_keychain=True)
    assert "private-error" not in str(caught.value)


def test_external_identity_selection_not_first_token(tmp_path):
    with patch("slack_mcp.edge_disk_auth.read_slack_tokens", return_value=(["fake-other", "fake-avi"], {})), \
         patch("slack_mcp.edge_disk_auth.read_slack_cookie", return_value=("fake-cookie", {})), \
         patch("slack_mcp.edge_disk_auth.probe_credentials", side_effect=[{"status": "identity_mismatch"}, {"status": "verified"}]):
        token, cookie, metadata = acquire_disk_credentials(tmp_path, "U_TEST", "example.slack.com", allow_keychain=True)
    assert token == "fake-avi"
    assert metadata["candidates_checked"] == 2
    assert metadata["browser_launched"] is False
    assert metadata["credentials_saved"] is False


def test_multiple_matching_identities_are_not_guessed(tmp_path):
    with patch("slack_mcp.edge_disk_auth.read_slack_tokens", return_value=(["fake-one", "fake-two"], {})), \
         patch("slack_mcp.edge_disk_auth.read_slack_cookie", return_value=("fake-cookie", {})), \
         patch("slack_mcp.edge_disk_auth.probe_credentials", return_value={"status": "verified"}):
        with pytest.raises(AuthenticationError, match="no unique pair"):
            acquire_disk_credentials(tmp_path, "U_TEST", "example.slack.com", allow_keychain=True)


def test_unrecognized_current_never_scans_alternate_manifests(tmp_path):
    profile = make_profile(tmp_path, [(1, KEY, FAKE_CONFIG)])
    (profile / "Local Storage/leveldb/CURRENT").write_text("../../not-a-manifest")
    with pytest.raises(AuthenticationError, match="CURRENT manifest"):
        read_slack_tokens(profile, "example.slack.com")
