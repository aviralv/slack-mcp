"""Only fake browser data is used to test the scoped, secret-safe disk probe."""

import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

from slack_mcp.edge_disk_probe import probe_profile


def test_only_slack_d_metadata_is_reported(tmp_path):
    profile = tmp_path / "Default"
    profile.mkdir()
    connection = sqlite3.connect(profile / "Cookies")
    connection.execute("CREATE TABLE cookies(host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB, path TEXT)")
    connection.executemany("INSERT INTO cookies VALUES (?, ?, ?, ?, ?)", [
        (".slack.com", "d", "", b"v10encrypted-cookie-secret", "/"),
        (".slack.com", "other", "unrelated-slack-secret", b"", "/"),
        (".other.com", "d", "unrelated-site-secret", b"", "/"),
    ])
    connection.commit()
    connection.close()
    directory = profile / "Local Storage" / "leveldb"
    directory.mkdir(parents=True)
    (directory / "000001.ldb").write_text("other-origin-secret")
    (directory / "LOCK").write_text("do-not-touch")
    before = (profile / "Cookies").read_bytes()
    result = probe_profile(profile)
    assert result["cookies"]["Cookies"] == {
        "status": "readable", "matching_d_rows": 1, "plaintext_present": False,
        "encrypted_present": True, "known_encryption_formats": ["v10"], "root_cookie_rows": 1,
    }
    assert result["cookies"]["Network/Cookies"] == {"status": "missing"}
    assert result["local_storage"]["database_files_openable"] == 1
    assert result["local_storage"]["slack_token_extraction_tested"] is False
    assert "secret" not in json.dumps(result)
    assert (profile / "Cookies").read_bytes() == before
    assert (directory / "LOCK").read_text() == "do-not-touch"


def test_permission_errors_preserve_named_gap(tmp_path):
    with patch.object(Path, "open", side_effect=PermissionError(1, "secret")), \
         patch("slack_mcp.edge_disk_probe.os.scandir", side_effect=PermissionError(1, "secret")):
        result = probe_profile(tmp_path)
    assert result["cookies"]["Cookies"] == {"status": "permission_denied", "errno": 1}
    assert result["local_storage"] == {"status": "permission_denied", "errno": 1}
    assert "secret" not in json.dumps(result)


def test_missing_profile_creates_nothing(tmp_path):
    missing = tmp_path / "missing"
    result = probe_profile(missing)
    assert result["local_storage"]["status"] == "missing"
    assert not missing.exists()
    assert result["credentials_saved"] is False
    assert result["keychain_requested"] is False
