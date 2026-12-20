"""Bread's look: banner images and the colours and footer shared by every embed.

The banners live in assets/ and are attached to the message that uses them, then shown
through an ``attachment://`` link. They are attached once, when the message is sent:
editing the message later keeps the attachment, so refreshing a post stays cheap.
Only a banner a message actually shows is attached, so nothing stray appears above the embed.
A server can override all of them with one image URL (``/setup banner``).
"""

from pathlib import Path

import discord

ASSET_DIR = Path(__file__).resolve().parent / "assets"

PANEL_BANNER = "panel_banner.png"
TRADE_BANNER = "trade_banner.png"
TICKET_BANNER = "ticket_banner.png"
BANNERS = (PANEL_BANNER, TRADE_BANNER, TICKET_BANNER)

COLOR = discord.Color(0xD9A05B)  # warm crust
FOOTER = "🍞 Bread"


def banner_file(name: str) -> discord.File:
    """A fresh File for one of the bundled banners. Files can only be sent once."""
    return discord.File(ASSET_DIR / name, filename=name)


def banner_ref(name: str, custom_url: str | None = None) -> str:
    """The image URL an embed should use: the server's own banner, or the bundled one."""
    return custom_url or f"attachment://{name}"


def banner_files(name: str, custom_url: str | None = None) -> list[discord.File]:
    """The files to send with a message whose embed uses banner_ref(name, custom_url)."""
    return [] if custom_url else [banner_file(name)]


# -- emoji. Bread draws its own pixel emoji (assets/emoji) and uploads them to the bot's
# *application emojis* at startup. Those work in every server, with no permission and nothing
# for server owners to install. If the upload fails, the plain Unicode emoji below are used.

EMOJI_DIR = ASSET_DIR / "emoji"
EMOJI_PREFIX = "bread_"
FALLBACK_EMOJI = {
    "trade": "🔄",
    "vouched": "✅",
    "gift": "🎁",
    "search": "🔎",
    "loaf": "🍞",
    "star": "⭐",
    "hourglass": "⏳",
    "scroll": "📋",
    "shield": "🛡️",
    "ticket": "🎫",
    "calendar": "📅",
}
_custom_emoji: dict[str, str] = {}


def emoji(key: str) -> str:
    """Text for an emoji: Bread's custom one if it was uploaded, else a Unicode stand-in."""
    return _custom_emoji.get(key) or FALLBACK_EMOJI[key]


def use_custom_emoji(mapping: dict[str, str]) -> None:
    """Replace the custom emoji in use. Called at startup with what was uploaded."""
    _custom_emoji.clear()
    _custom_emoji.update(mapping)


def emoji_files() -> dict[str, Path]:
    """Short name -> image file, for every emoji Bread ships."""
    return {
        key: EMOJI_DIR / f"{EMOJI_PREFIX}{key}.png"
        for key in FALLBACK_EMOJI
        if (EMOJI_DIR / f"{EMOJI_PREFIX}{key}.png").is_file()
    }
