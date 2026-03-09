"""Configuration for the Slack MCP server."""

from pathlib import Path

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
    base_url: str = Field(
        default="https://slack.com/api",
        description="Slack API base URL",
    )
