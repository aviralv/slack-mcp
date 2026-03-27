"""Slack MCP server — entry point."""

from contextlib import asynccontextmanager

from fastmcp import FastMCP

from slack_mcp.auth import AuthenticationError, TokenManager
from slack_mcp.config import SlackConfig
from slack_mcp.tools import register_tools


@asynccontextmanager
async def lifespan(server: FastMCP):
    config = SlackConfig()
    auth = TokenManager(config.token_path, config.firefox_profile_base)

    try:
        auth.ensure_authenticated()
    except AuthenticationError as e:
        raise RuntimeError(
            f"Slack authentication failed: {e}\n"
            "Run: slack-mcp-auth"
        ) from e

    yield {"auth": auth, "config": config}


mcp = FastMCP(
    name="slack",
    instructions=(
        "Slack MCP for searching messages, reading channels, sending messages, "
        "resolving links, and looking up users.\n\n"
        "Tools:\n"
        "- slack_search: Search messages and files by query\n"
        "- slack_channel_history: Read channel or DM history (by name or ID)\n"
        "- slack_send_message: Send a message to a channel or DM\n"
        "- slack_resolve_link: Parse a Slack permalink into message + thread\n"
        "- slack_users: Look up a user by name\n"
        "- slack_my_starred: List starred channels, DMs, and group chats\n"
        "- slack_thread: Read thread replies by channel + timestamp\n"
        "- slack_saved: List 'Save for later' items with due dates\n"
        "- slack_batch_history: Fetch history for multiple channels/DMs in one call "
        "(parallel, connection-reusing)\n\n"
        "Note: slack_send_message is destructive — confirm with the user before sending."
    ),
    lifespan=lifespan,
)

register_tools(mcp)


def main():
    mcp.run()
