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


def masked_crc(data):
    from ccl_simplesnappy.ccl_simplesnappy import crc32c
    value = crc32c(data)
    return (((value >> 15) | (value << 17)) + 0xa282ead8) & 0xffffffff


def log_block(data):
    return struct.pack("<IHB", masked_crc(b"\x01" + data), len(data), 1) + data


def write_log(path, entries, seq=100):
    data = bytearray(struct.pack("<QI", seq, len(entries)))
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


def test_independent_origin_tombstone_does_not_delete_app_config(tmp_path):
    workspace_key = b"_https://example.slack.com\x00\x01localConfig_v2"
    profile = make_profile(tmp_path, [(1, KEY, FAKE_CONFIG), (0, workspace_key, b"")])
    tokens, metadata = read_slack_tokens(profile, "example.slack.com")
    assert tokens == ["xoxc-fake-one", "xoxc-fake-two"]
    assert metadata["current_config_count"] == 1


def test_independent_live_origins_both_contribute_candidates(tmp_path):
    workspace_key = b"_https://example.slack.com\x00\x01localConfig_v2"
    profile = make_profile(tmp_path, [(1, KEY, FAKE_CONFIG),
        (1, workspace_key, b'\x01{"token":"xoxc-fake-workspace"}')])
    tokens, metadata = read_slack_tokens(profile, "example.slack.com")
    assert set(tokens) == {"xoxc-fake-one", "xoxc-fake-two", "xoxc-fake-workspace"}
    assert metadata["current_config_count"] == 2


def test_required_wal_cannot_be_replaced_by_later_log(tmp_path):
    profile = make_profile(tmp_path, [(1, KEY, FAKE_CONFIG)])
    directory = profile / "Local Storage/leveldb"
    (directory / "000002.log").rename(directory / "000003.log")
    with pytest.raises(AuthenticationError, match="required active log is missing"):
        read_slack_tokens(profile, "example.slack.com")


def test_new_eligible_wal_during_read_requires_retry(tmp_path):
    profile = make_profile(tmp_path, [(1, KEY, FAKE_CONFIG)])
    directory = profile / "Local Storage/leveldb"
    from ccl_chromium_reader.storage_formats import ccl_leveldb
    original = ccl_leveldb.LogFile.__iter__
    def new_log(reader):
        yield from original(reader)
        write_log(directory / "000003.log", [(0, KEY, b"")], seq=200)
    with patch.object(ccl_leveldb.LogFile, "__iter__", new_log):
        with pytest.raises(AuthenticationError, match="changed during the read"):
            read_slack_tokens(profile, "example.slack.com")


def test_corrupt_sequence_crc_cannot_resurrect_old_record(tmp_path):
    profile = make_profile(tmp_path, [])
    path = profile / "Local Storage/leveldb/000002.log"
    write_log(path, [(1, KEY, FAKE_CONFIG)], seq=100)
    first = path.read_bytes()
    write_log(path, [(0, KEY, b"")], seq=200)
    second = path.read_bytes()
    path.write_bytes(first + second)
    with pytest.raises(AuthenticationError, match="deleted"):
        read_slack_tokens(profile, "example.slack.com")
    corrupt = bytearray(first)
    corrupt[7:15] = struct.pack("<Q", 300)
    path.write_bytes(corrupt + second)
    with pytest.raises(AuthenticationError, match="checksum"):
        read_slack_tokens(profile, "example.slack.com")


def test_corrupt_manifest_checksum_rejected(tmp_path):
    profile = make_profile(tmp_path, [(1, KEY, FAKE_CONFIG)])
    path = profile / "Local Storage/leveldb/MANIFEST-000001"
    data = bytearray(path.read_bytes())
    data[0] ^= 1
    path.write_bytes(data)
    with pytest.raises(AuthenticationError, match="checksum"):
        read_slack_tokens(profile, "example.slack.com")


def table_block(entries, compressed=False):
    raw = bytearray()
    for key, value in entries:
        raw.extend(varint(0) + varint(len(key)) + varint(len(value)) + key + value)
    raw.extend(struct.pack("<II", 0, 1))
    if compressed:
        import snappy
        payload = snappy.compress(bytes(raw))
    else:
        payload = bytes(raw)
    kind = bytes([int(compressed)])
    return payload + kind + struct.pack("<I", masked_crc(payload + kind)), len(payload)


def add_table(profile, seq=150, compressed=False):
    directory = profile / "Local Storage/leveldb"
    internal_key = KEY + struct.pack("<Q", (seq << 8) | 1)
    data, data_length = table_block([(internal_key, FAKE_CONFIG)], compressed)
    meta, meta_length = table_block([])
    index, index_length = table_block([(internal_key, varint(0) + varint(data_length))])
    meta_offset = len(data)
    index_offset = meta_offset + len(meta)
    handles = varint(meta_offset) + varint(meta_length) + varint(index_offset) + varint(index_length)
    footer = handles.ljust(40, b"\x00") + struct.pack("<Q", 0xdb4775248b80fb57)
    table = data + meta + index + footer
    (directory / "000003.ldb").write_bytes(table)
    new_file = (bytes([7, 0, 3]) + varint(len(table)) + varint(len(internal_key)) + internal_key +
                varint(len(internal_key)) + internal_key)
    (directory / "MANIFEST-000001").write_bytes(log_block(bytes([2, 2]) + new_file + bytes([4]) + varint(seq)))
    return directory / "000003.ldb", data_length


@pytest.mark.parametrize("compressed", [False, True])
def test_sstable_and_wal_precedence_with_valid_checksums(tmp_path, compressed):
    profile = make_profile(tmp_path, [(1, KEY, b'\x01{"token":"xoxc-fake-old"}')])
    add_table(profile, seq=150, compressed=compressed)
    assert read_slack_tokens(profile, "example.slack.com")[0] == ["xoxc-fake-one", "xoxc-fake-two"]
    write_log(profile / "Local Storage/leveldb/000002.log", [(0, KEY, b"")], seq=200)
    with pytest.raises(AuthenticationError, match="deleted"):
        read_slack_tokens(profile, "example.slack.com")


def test_required_previous_wal_presence(tmp_path):
    profile = make_profile(tmp_path, [(1, KEY, FAKE_CONFIG)])
    directory = profile / "Local Storage/leveldb"
    (directory / "MANIFEST-000001").write_bytes(log_block(bytes([2, 2, 9, 1, 4, 100])))
    with pytest.raises(AuthenticationError, match="required active log is missing"):
        read_slack_tokens(profile, "example.slack.com")


def test_sstable_index_checksum_rejected(tmp_path):
    profile = make_profile(tmp_path, [])
    path, _ = add_table(profile)
    data = bytearray(path.read_bytes())
    data[-49] ^= 1
    path.write_bytes(data)
    with pytest.raises(AuthenticationError, match="table checksum"):
        read_slack_tokens(profile, "example.slack.com")


def test_unreferenced_sstable_is_not_parsed(tmp_path):
    profile = make_profile(tmp_path, [])
    add_table(profile)
    (profile / "Local Storage/leveldb/000004.ldb").write_bytes(b"not-an-active-table")
    assert len(read_slack_tokens(profile, "example.slack.com")[0]) == 2


def test_sstable_data_checksum_rejected(tmp_path):
    profile = make_profile(tmp_path, [])
    path, data_length = add_table(profile)
    data = bytearray(path.read_bytes())
    data[data_length + 1] ^= 1
    path.write_bytes(data)
    with pytest.raises(AuthenticationError, match="table checksum"):
        read_slack_tokens(profile, "example.slack.com")


@pytest.mark.parametrize("inconclusive", [
    {"status": "http_error", "http_status": 429},
    {"status": "http_error", "http_status": 503},
    {"status": "unexpected_response"},
    {"status": "probe_failed"},
    {"status": "auth_failed", "error": "ratelimited"},
])
def test_verified_plus_inconclusive_is_not_unique(tmp_path, inconclusive):
    with patch("slack_mcp.edge_disk_auth.read_slack_tokens", return_value=(["fake-one", "fake-two"], {})), \
         patch("slack_mcp.edge_disk_auth.read_slack_cookie", return_value=("fake-cookie", {})), \
         patch("slack_mcp.edge_disk_auth.probe_credentials", side_effect=[{"status": "verified"}, inconclusive]):
        with pytest.raises(AuthenticationError, match="inconclusive"):
            acquire_disk_credentials(tmp_path, "U_TEST", "example.slack.com")


def test_network_cookie_path_supported_when_root_missing(tmp_path):
    profile = cookie_profile(tmp_path, [(".slack.com", "d", "/", "xoxd-fake", b"", "")])
    (profile / "Network").mkdir()
    (profile / "Cookies").rename(profile / "Network/Cookies")
    with patch("slack_mcp.edge_disk_auth.subprocess.run") as keychain:
        assert read_slack_cookie(profile)[0] == "xoxd-fake"
        keychain.assert_not_called()


def test_ambiguous_cookie_stores_are_not_guessed(tmp_path):
    profile = cookie_profile(tmp_path, [(".slack.com", "d", "/", "xoxd-fake", b"", "")])
    (profile / "Network").mkdir()
    (profile / "Network/Cookies").write_bytes((profile / "Cookies").read_bytes())
    with patch("slack_mcp.edge_disk_auth.subprocess.run") as keychain:
        with pytest.raises(AuthenticationError, match="ambiguous"):
            read_slack_cookie(profile, allow_keychain=True)
        keychain.assert_not_called()
