"""Configuration for the Slack MCP server."""

from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class SlackConfig(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SLACK_MCP_",
        env_file=".env",
        extra="ignore",
    )

    token_path: Path = Field(
        default=Path.home() / ".claude" / "tokens" / "slack-token.json",
        description="Path to the Slack token file (xoxc + d cookie)",
    )
    firefox_profile_base: Path = Field(
        default=Path.home() / "Library" / "Application Support" / "Firefox" / "Profiles",
        description="Base directory for Firefox profiles",
    )
    auth_sources: tuple[Literal["edge", "firefox"], ...] = Field(
        default=("edge", "firefox"), min_length=1,
        description="Acquisition order; existing cached credentials are reused until invalid",
    )
    edge_profile_path: Path | None = Field(
        default=None, description="Exact Edge Profile Path from edge://version; never auto-selected",
    )
    edge_keychain_access: bool = Field(
        default=False, description="Explicitly approve reading Microsoft Edge Safe Storage for Slack d-cookie decryption",
    )
    expected_user_id: str | None = Field(
        default=None, description="Expected Slack user ID for all sources and cached credentials when configured; required for Edge",
    )
    expected_workspace: str | None = Field(
        default=None, description="Expected workspace hostname for all sources and cached credentials when configured, e.g. example.slack.com",
    )
    base_url: str = Field(
        default="https://slack.com/api",
        description="Slack API base URL",
    )
    cb_failure_threshold: int = Field(
        default=5,
        description="Circuit breaker: consecutive 5xx failures before opening",
    )
    cb_recovery_timeout: float = Field(
        default=60.0,
        description="Circuit breaker: seconds before transitioning OPEN → HALF_OPEN",
    )
    mark_read_tool: bool = Field(
        default=False,
        description="Enable the slack_mark_read tool (disabled by default)",
    )
    reaction_tools: bool = Field(
        default=False,
        description="Enable slack_add_reaction and slack_remove_reaction (disabled by default)",
    )
    enabled_tools: str | None = Field(
        default=None,
        description="Comma-separated list of tool names to register. None = all tools.",
    )
