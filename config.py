"""Configuration for Bread, loaded from environment variables."""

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
    guild_id: int
    trade_category_id: int
    trade_channel_id: int
    ticket_category_id: int
    staff_role_id: int
    log_channel_id: int


def load_config() -> Config:
    load_dotenv(BASE_DIR / ".env")
    errors: list[str] = []

    def read(name: str) -> str:
        value = os.getenv(name, "").strip()
        if not value:
            errors.append(f"{name} is missing")
        return value

    def read_id(name: str) -> int:
        value = read(name)
        if not value:
            return 0
        if not (value.isascii() and value.isdecimal()) or int(value) == 0:
            errors.append(f"{name} must be a numeric Discord ID")
            return 0
        return int(value)

    config = Config(
        discord_token=read("DISCORD_TOKEN"),
        guild_id=read_id("GUILD_ID"),
        trade_category_id=read_id("TRADE_CATEGORY_ID"),
        trade_channel_id=read_id("TRADE_CHANNEL_ID"),
        ticket_category_id=read_id("TICKET_CATEGORY_ID"),
        staff_role_id=read_id("STAFF_ROLE_ID"),
        log_channel_id=read_id("LOG_CHANNEL_ID"),
    )
    if errors:
        raise ConfigError("Invalid configuration:\n- " + "\n- ".join(errors))
    return config
