"""Configuration for Bread.

The only thing Bread needs from the environment is the bot token. Everything that
belongs to a server (its channels, categories and staff role) is created by
``/setup start`` and stored per server in the database, see GuildSettings.
"""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
# Resolves to /app/data/bot.db inside the Docker image.
DATABASE_PATH = BASE_DIR / "data" / "bot.db"


class ConfigError(RuntimeError):
    """Raised when required environment variables are missing or invalid."""


@dataclass(frozen=True)
class Config:
    discord_token: str = field(repr=False)


def load_config() -> Config:
    load_dotenv(BASE_DIR / ".env")
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise ConfigError("Invalid configuration:\n- DISCORD_TOKEN is missing")
    return Config(discord_token=token)


# The settings table keys that make up a server's setup, in the order /setup start makes them.
SETTING_KEYS = (
    "trade_category_id",
    "panel_channel_id",
    "trade_channel_id",
    "ticket_category_id",
    "staff_role_id",
    "log_channel_id",
)


@dataclass(frozen=True)
class GuildSettings:
    """Where Bread lives in one server. Stored by ID, so renaming or moving a channel
    never breaks anything."""

    guild_id: int
    trade_category_id: int
    panel_channel_id: int
    trade_channel_id: int
    ticket_category_id: int
    staff_role_id: int
    log_channel_id: int

    @classmethod
    def from_values(cls, guild_id: int, values: dict[str, str]) -> "GuildSettings | None":
        """Build from raw settings rows. None if the server hasn't been fully set up."""
        try:
            ids = {key: int(values[key]) for key in SETTING_KEYS}
        except (KeyError, ValueError):
            return None
        return cls(guild_id=guild_id, **ids)
