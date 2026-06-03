"""Intent-shaped MCP tools for slack-mcp."""

from __future__ import annotations

from fastmcp import FastMCP

from slack_mcp.config import SlackConfig
from slack_mcp.intent.files import register_files
from slack_mcp.intent.reads import register_reads
from slack_mcp.intent.writes import register_writes


def register_intent_tools(mcp: FastMCP, config: SlackConfig | None = None) -> None:
    """Register all intent tools on the given FastMCP instance."""
    register_writes(mcp)
    register_files(mcp)
    register_reads(mcp)
