"""Edge routing, credential persistence, and preserved Firefox behavior."""

import json
import stat
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from slack_mcp.auth import AuthenticationError, TokenManager, main
from slack_mcp.config import SlackConfig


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
    manager._find_slack_profile = Mock(return_value=Path("fake-profile"))
    manager._extract_xoxc_token = Mock(return_value="xoxc-fake")
    manager._extract_d_cookie = Mock(return_value="xoxd-fake%2B")
    assert manager.refresh_from_firefox() == ("xoxc-fake", "xoxd-fake%2B")
    assert json.loads(manager._token_path.read_text())["source"] == "firefox-localstorage"


def test_existing_cache_never_launches_a_browser(manager):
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
    manager.refresh = Mock()
    with patch("slack_mcp.intent._helpers.SlackClient") as client, \
         patch("slack_mcp.intent._helpers.asyncio.to_thread", new_callable=AsyncMock) as thread:
        api = AsyncMock(side_effect=[SlackAPIError("invalid_auth", "auth.test"), {"ok": True}])
        client.return_value.__aenter__.return_value.api_call = api
        assert await _slack_call(manager, SlackConfig(), "auth.test") == {"ok": True}
        thread.assert_awaited_once_with(manager.refresh)
        assert api.await_count == 2


@pytest.mark.parametrize("sources", [(), ("chrome",)])
def test_invalid_source_configuration(tmp_path, sources):
    with pytest.raises(ValueError):
        TokenManager(tmp_path / "tokens", tmp_path / "ff", auth_sources=sources)
