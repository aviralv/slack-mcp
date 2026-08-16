"""Dispatcher tests for slack_files."""

import json
from unittest.mock import AsyncMock, patch

import pytest

from slack_mcp.intent.files import _slack_files_impl
from slack_mcp.intent.schemas import FilesDownload, FilesGetById, FilesList, FilesUpload


def _parse(raw: str) -> dict:
    return json.loads(
        raw.split("[BEGIN UNTRUSTED CONTENT FROM Slack]\n")[1]
        .split("\n[END UNTRUSTED CONTENT")[0]
    )


class TestSlackFilesImpl:
    async def test_list_by_channel_ts_returns_files(self, mock_ctx):
        payload = FilesList(
            action="list", channel="C001", ts="1234567890.123",
        )

        with patch("slack_mcp.intent.files._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {"messages": [{
                "files": [
                    {"id": "F1", "name": "a.png", "filetype": "png", "size": 1024,
                     "mimetype": "image/png"},
                ]
            }]}
            result = await _slack_files_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["type"] == "file_list"
        assert len(data["files"]) == 1
        assert data["files"][0]["id"] == "F1"

    async def test_list_by_url_parses_and_calls_history(self, mock_ctx):
        payload = FilesList(
            action="list",
            url="https://leanix.slack.com/archives/C0A28Q1BUR1/p1772719559214009",
        )

        with patch("slack_mcp.intent.files._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {"messages": [{"files": []}]}
            result = await _slack_files_impl(mock_ctx, payload)

        # The dispatcher must parse the URL into channel + ts
        kwargs = mock_call.call_args[1]
        assert kwargs["channel"] == "C0A28Q1BUR1"
        assert kwargs["oldest"].startswith("1772719559.214009")
        data = _parse(result)
        assert data["type"] == "file_list"

    async def test_list_no_files_returns_empty(self, mock_ctx):
        payload = FilesList(
            action="list", channel="C001", ts="1234567890.123",
        )

        with patch("slack_mcp.intent.files._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {"messages": [{}]}
            result = await _slack_files_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["files"] == []

    async def test_download_writes_file_to_tempdir(self, mock_ctx, tmp_path):
        payload = FilesDownload(
            action="download", file_id="F0B705DA3LJ", save_dir=str(tmp_path),
        )

        with patch("slack_mcp.intent.files._slack_call", new_callable=AsyncMock) as mock_call, \
             patch("slack_mcp.intent.files._slack_download", new_callable=AsyncMock) as mock_dl:
            mock_call.return_value = {"file": {
                "name": "report.pdf",
                "url_private_download": "https://files.slack.com/...",
                "mimetype": "application/pdf",
                "title": "Report",
                "user": "U001",
            }}
            mock_dl.return_value = b"%PDF-..."
            result = await _slack_files_impl(mock_ctx, payload)

        data = _parse(result)
        assert data["type"] == "file_downloaded"
        assert data["file_id"] == "F0B705DA3LJ"
        assert "report.pdf" in data["path"]
        assert (tmp_path / "report.pdf").exists()

    async def test_get_by_id_returns_metadata(self, mock_ctx):
        payload = FilesGetById(action="get_by_id", file_id="F0B705DA3LJ")

        with patch("slack_mcp.intent.files._slack_call", new_callable=AsyncMock) as mock_call:
            mock_call.return_value = {"file": {
                "id": "F0B705DA3LJ",
                "name": "report.pdf",
                "filetype": "pdf",
                "size": 2048,
                "mimetype": "application/pdf",
                "user": "U001",
            }}
            result = await _slack_files_impl(mock_ctx, payload)

        assert mock_call.call_args[0][2] == "files.info"
        data = _parse(result)
        assert data["type"] == "file_metadata"
        assert data["file_id"] == "F0B705DA3LJ"
        assert data["uploaded_by"] == "U001"

    async def test_upload_uses_external_upload_helper(self, mock_ctx, tmp_path):
        upload_path = tmp_path / "notes.md"
        upload_path.write_text("# Notes\n", encoding="utf-8")
        payload = FilesUpload(
            action="upload",
            channel="C001",
            file_path=str(upload_path),
            title="Meeting notes",
            initial_comment="Here are the notes",
            thread_ts="1234567890.123",
        )

        with patch("slack_mcp.intent.files._slack_upload_external", new_callable=AsyncMock) as mock_upload:
            mock_upload.return_value = {"files": [{"id": "F123"}]}
            result = await _slack_files_impl(mock_ctx, payload)

        kwargs = mock_upload.call_args.kwargs
        assert kwargs["channel"] == "C001"
        assert kwargs["path"] == upload_path.resolve()
        assert kwargs["title"] == "Meeting notes"
        assert kwargs["initial_comment"] == "Here are the notes"
        assert kwargs["thread_ts"] == "1234567890.123"
        data = _parse(result)
        assert data["type"] == "file_uploaded"
        assert data["file_id"] == "F123"
        assert data["size_bytes"] == len("# Notes\n")

    async def test_upload_resolves_user_id_to_dm(self, mock_ctx, tmp_path):
        upload_path = tmp_path / "notes.md"
        upload_path.write_text("# Notes\n", encoding="utf-8")
        payload = FilesUpload(
            action="upload",
            channel="U123456789",
            file_path=str(upload_path),
        )

        with patch("slack_mcp.intent.files._slack_call", new_callable=AsyncMock) as mock_call, \
             patch("slack_mcp.intent.files._slack_upload_external", new_callable=AsyncMock) as mock_upload:
            mock_call.return_value = {"channel": {"id": "D123"}}
            mock_upload.return_value = {"files": [{"id": "F123"}]}
            result = await _slack_files_impl(mock_ctx, payload)

        assert mock_call.call_args[0][2] == "conversations.open"
        assert mock_call.call_args[1]["users"] == "U123456789"
        assert mock_upload.call_args.kwargs["channel"] == "D123"
        data = _parse(result)
        assert data["channel_id"] == "D123"
