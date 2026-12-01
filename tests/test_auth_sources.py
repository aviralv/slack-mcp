"""Edge routing, credential persistence, and preserved Firefox behavior."""

import json
import stat
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call, patch

import pytest

from slack_mcp.auth import AuthenticationError, TokenManager, main
from slack_mcp.config import SlackConfig


@pytest.fixture(autouse=True)
def no_network():
    with patch("slack_mcp.edge_auth_probe.httpx.Client", side_effect=AssertionError("offline test")) as client:
        yield
        client.assert_not_called()


@pytest.fixture
def manager(tmp_path):
    return TokenManager(
        tmp_path / "token.json", tmp_path / "firefox",
        edge_profile_path=tmp_path / "Edge" / "Default",
        expected_user_id="U_TEST", expected_workspace="example.slack.com",
    )


def test_edge_is_default_and_firefox_is_retained():
    assert SlackConfig().auth_sources == ("edge", "firefox")


def test_edge_first_does_not_call_firefox(manager):
    manager.refresh_from_edge = Mock(return_value=("fake-token", "fake-cookie"))
    manager.refresh_from_firefox = Mock()
    assert manager.refresh() == ("fake-token", "fake-cookie")
    manager.refresh_from_firefox.assert_not_called()


@pytest.mark.parametrize("error", [AuthenticationError("Edge busy"), PermissionError("private-data")])
def test_firefox_fallback(manager, error):
    manager.refresh_from_edge = Mock(side_effect=error)
    manager.refresh_from_firefox = Mock(return_value=("fake-token", "fake-cookie"))
    assert manager.refresh() == ("fake-token", "fake-cookie")
    manager.refresh_from_firefox.assert_called_once()


def test_firefox_only_still_supported(tmp_path):
    manager = TokenManager(tmp_path / "tokens", tmp_path / "ff", auth_sources=("firefox",))
    manager.refresh_from_edge = Mock()
    manager.refresh_from_firefox = Mock(return_value=("token", "cookie"))
    assert manager.refresh() == ("token", "cookie")
    manager.refresh_from_edge.assert_not_called()


def test_all_sources_fail_safely(manager):
    manager.refresh_from_edge = Mock(side_effect=AuthenticationError("Edge running"))
    manager.refresh_from_firefox = Mock(side_effect=PermissionError("xoxc-secret"))
    with pytest.raises(AuthenticationError) as caught:
        manager.refresh()
    assert "edge: Edge running" in str(caught.value)
    assert "firefox: acquisition failed (PermissionError)" in str(caught.value)
    assert "xoxc-secret" not in str(caught.value)
    assert not manager._token_path.exists()


def test_missing_edge_selection_cannot_guess_profile(tmp_path):
    manager = TokenManager(tmp_path / "tokens", tmp_path / "ff", auth_sources=("edge",))
    with patch("slack_mcp.edge_disk_auth.acquire_disk_credentials") as acquire:
        with pytest.raises(AuthenticationError, match="edge_profile_path"):
            manager.refresh()
        acquire.assert_not_called()


def test_edge_saves_only_after_acquisition_verified(manager):
    with patch("slack_mcp.edge_disk_auth.acquire_disk_credentials", return_value=("xoxc-fake", "xoxd-fake", {})) as acquire:
        assert manager.refresh_from_edge() == ("xoxc-fake", "xoxd-fake")
    acquire.assert_called_once_with(manager._edge_profile_path, "U_TEST", "example.slack.com", allow_keychain=False)
    data = json.loads(manager._token_path.read_text())
    assert data["source"] == "edge-localstorage"
    assert stat.S_IMODE(manager._token_path.stat().st_mode) == 0o600


def test_failed_edge_does_not_overwrite_cache(manager):
    manager._token_path.write_text("existing-cache")
    with patch("slack_mcp.edge_disk_auth.acquire_disk_credentials", side_effect=AuthenticationError("identity mismatch")):
        with pytest.raises(AuthenticationError):
            manager.refresh_from_edge()
    assert manager._token_path.read_text() == "existing-cache"


def test_atomic_write_failure_preserves_existing_file(manager):
    manager._token_path.write_text("existing-cache")
    manager._xoxc_token, manager._d_cookie = "xoxc-fake", "xoxd-fake"
    with patch("slack_mcp.auth.os.replace", side_effect=OSError):
        with pytest.raises(OSError):
            manager._save_to_file()
    assert manager._token_path.read_text() == "existing-cache"
    assert list(manager._token_path.parent.iterdir()) == [manager._token_path]


def test_firefox_extraction_and_source_label_unchanged(manager):
    manager._expected_user_id = manager._expected_workspace = None
    manager._find_slack_profile = Mock(return_value=Path("fake-profile"))
    manager._extract_xoxc_token = Mock(return_value="xoxc-fake")
    manager._extract_d_cookie = Mock(return_value="xoxd-fake%2B")
    assert manager.refresh_from_firefox() == ("xoxc-fake", "xoxd-fake%2B")
    assert json.loads(manager._token_path.read_text())["source"] == "firefox-localstorage"


def test_existing_cache_never_launches_a_browser(manager):
    manager._expected_user_id = manager._expected_workspace = None
    manager._token_path.write_text(json.dumps({"xoxc_token": "fake", "d_cookie": "fake"}))
    manager.refresh = Mock()
    manager.ensure_authenticated()
    assert manager.get_credentials() == ("fake", "fake")
    manager.refresh.assert_not_called()


def test_missing_cache_uses_ordered_refresh(manager):
    manager.refresh = Mock()
    manager.ensure_authenticated()
    manager.refresh.assert_called_once()


def test_configurable_profile_and_order(monkeypatch):
    monkeypatch.setenv("SLACK_MCP_AUTH_SOURCES", '["firefox", "edge"]')
    monkeypatch.setenv("SLACK_MCP_EDGE_PROFILE_PATH", "/example/Edge/Profile 2")
    assert SlackConfig().auth_sources == ("firefox", "edge")
    assert SlackConfig().edge_profile_path == Path("/example/Edge/Profile 2")


def test_cli_redacts_credentials(tmp_path, capsys):
    with patch("sys.argv", ["slack-mcp-auth", "--source", "firefox", "--token-path", str(tmp_path / "tokens")]), \
         patch("slack_mcp.auth.TokenManager") as cls:
        cls.return_value.refresh.return_value = ("xoxc-secret", "xoxd-secret")
        main()
        assert cls.call_args.kwargs["auth_sources"] == ("firefox",)
    output = capsys.readouterr().out
    assert "values are redacted" in output
    assert "xoxc-secret" not in output and "xoxd-secret" not in output


@pytest.mark.asyncio
async def test_invalid_auth_uses_ordered_refresh_off_event_loop(manager):
    from slack_mcp.intent._helpers import _slack_call
    from slack_mcp.slack_client import SlackAPIError

    manager.get_credentials = Mock(return_value=("fake", "fake"))
    manager.refresh_after_failure = Mock(return_value=("new-fake", "new-cookie"))
    with patch("slack_mcp.intent._helpers.SlackClient") as client, \
         patch("slack_mcp.intent._helpers.asyncio.to_thread", new_callable=AsyncMock,
               side_effect=lambda function, *args: function(*args)) as thread:
        api = AsyncMock(side_effect=[SlackAPIError("invalid_auth", "auth.test"), {"ok": True}])
        client.return_value.__aenter__.return_value.api_call = api
        assert await _slack_call(manager, SlackConfig(), "auth.test") == {"ok": True}
        thread.assert_has_awaits([call(manager.get_credentials), call(manager.refresh_after_failure, ("fake", "fake"))])
        manager.get_credentials.assert_called_once()
        assert client.call_args_list[1].args[1:3] == ("new-fake", "new-cookie")
        assert api.await_count == 2


@pytest.mark.parametrize("sources", [(), ("chrome",)])
def test_invalid_source_configuration(tmp_path, sources):
    with pytest.raises(ValueError):
        TokenManager(tmp_path / "tokens", tmp_path / "ff", auth_sources=sources)


def mock_firefox(manager):
    manager._find_slack_profile = Mock(return_value=Path("fake-profile"))
    manager._extract_xoxc_token = Mock(return_value="xoxc-fake")
    manager._extract_d_cookie = Mock(return_value="xoxd-fake")


def test_firefox_fallback_checks_configured_identity_before_saving(manager):
    mock_firefox(manager)
    manager.refresh_from_edge = Mock(side_effect=AuthenticationError("Edge unavailable"))
    with patch("slack_mcp.edge_auth_probe.probe_credentials", return_value={"status": "verified"}) as probe:
        assert manager.refresh() == ("xoxc-fake", "xoxd-fake")
    probe.assert_called_once_with("xoxc-fake", "xoxd-fake", "U_TEST", "example.slack.com")


def test_wrong_identity_on_firefox_fallback_preserves_existing_file(manager):
    mock_firefox(manager)
    manager._token_path.write_text("existing-cache")
    manager.refresh_from_edge = Mock(side_effect=AuthenticationError("Edge unavailable"))
    with patch("slack_mcp.edge_auth_probe.probe_credentials", return_value={"status": "identity_mismatch"}):
        with pytest.raises(AuthenticationError, match="configured Slack user"):
            manager.refresh()
    assert manager._token_path.read_text() == "existing-cache"
    assert manager._xoxc_token is None


def test_partial_identity_pin_cannot_silently_fall_back(manager):
    mock_firefox(manager)
    manager._expected_workspace = None
    with pytest.raises(AuthenticationError, match="Both expected_user_id"):
        manager.refresh_from_firefox()
    assert not manager._token_path.exists()


def test_cached_credentials_must_match_configured_identity(manager):
    manager._token_path.write_text(json.dumps({"xoxc_token": "xoxc-fake", "d_cookie": "xoxd-fake"}))
    with patch("slack_mcp.edge_auth_probe.probe_credentials", return_value={"status": "identity_mismatch"}):
        with pytest.raises(AuthenticationError, match="configured Slack user"):
            manager.get_credentials()
    assert manager._xoxc_token is None


def test_verified_cache_is_validated_once_then_reused(manager):
    manager._token_path.write_text(json.dumps({"xoxc_token": "xoxc-fake", "d_cookie": "xoxd-fake"}))
    with patch("slack_mcp.edge_auth_probe.probe_credentials", return_value={"status": "verified"}) as probe:
        manager.ensure_authenticated()
        assert manager.get_credentials() == ("xoxc-fake", "xoxd-fake")
        assert manager.get_credentials() == ("xoxc-fake", "xoxd-fake")
    probe.assert_called_once()


@pytest.mark.asyncio
async def test_concurrent_invalid_auth_serializes_and_reuses_refresh(manager):
    import asyncio
    import threading
    from slack_mcp.intent._helpers import _slack_call
    from slack_mcp.slack_client import SlackAPIError

    manager._xoxc_token, manager._d_cookie = "old-fake", "old-cookie"
    both_api_calls = asyncio.Event()
    both_refresh_attempts = threading.Event()
    release = threading.Event()
    state_lock = threading.Lock()
    state = {"api": 0, "attempts": 0, "active": 0, "max_active": 0}
    original = manager.refresh_after_failure
    def attempted(failed):
        with state_lock:
            state["attempts"] += 1
            if state["attempts"] == 2:
                both_refresh_attempts.set()
        return original(failed)
    manager.refresh_after_failure = Mock(side_effect=attempted)
    def provider():
        with state_lock:
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
        try:
            if not release.wait(3):
                raise TimeoutError("fake test coordination timed out")
            return "new-fake", "new-cookie"
        finally:
            with state_lock:
                state["active"] -= 1
    manager.refresh_from_edge = Mock(side_effect=provider)
    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def api_call(self, method, **kwargs):
            state["api"] += 1
            number = state["api"]
            if number <= 2:
                if number == 2:
                    both_api_calls.set()
                await both_api_calls.wait()
                raise SlackAPIError("invalid_auth", method)
            return {"ok": True}
    with patch("slack_mcp.intent._helpers.SlackClient", FakeClient):
        tasks = [asyncio.create_task(_slack_call(manager, SlackConfig(), "auth.test")) for _ in range(2)]
        try:
            assert await asyncio.to_thread(both_refresh_attempts.wait, 2)
        finally:
            release.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks), 5)
    assert results == [{"ok": True}, {"ok": True}]
    assert state["max_active"] == 1
    manager.refresh_from_edge.assert_called_once()


def test_firefox_temp_copies_are_private_per_reader(tmp_path):
    import sqlite3
    import threading
    from concurrent.futures import ThreadPoolExecutor

    profile = tmp_path / "profile"
    directory = profile / "storage/default/https+++app.slack.com/ls"
    directory.mkdir(parents=True)
    db = sqlite3.connect(directory / "data.sqlite")
    db.execute("CREATE TABLE data(key TEXT, value BLOB, compression_type INTEGER)")
    db.execute("INSERT INTO data VALUES (?, ?, ?)", ("localConfig_v2", b'{"token":"xoxc-fake"}', 0))
    db.commit()
    db.close()
    readers = [TokenManager(tmp_path / f"token-{number}", tmp_path) for number in range(2)]
    destinations = []
    barrier = threading.Barrier(2, timeout=3)
    for reader in readers:
        original = reader._copy_sqlite
        def copy(source, destination, original=original):
            destinations.append(destination)
            original(source, destination)
            barrier.wait()
        reader._copy_sqlite = copy
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda reader: reader._extract_xoxc_token(profile), readers))
    assert results == ["xoxc-fake", "xoxc-fake"]
    assert len({path.parent for path in destinations}) == 2
    assert all(not path.parent.exists() for path in destinations)
