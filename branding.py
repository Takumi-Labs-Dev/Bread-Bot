"""Bread's look: banner images and the colours and footer shared by every embed.

The banners live in assets/ and are attached to the message that uses them, then shown
through an ``attachment://`` link. They are attached once, when the message is sent:
editing the message later keeps the attachment, so refreshing a post stays cheap.
A server can override all of them with one image URL (``/setup banner``).
"""

from pathlib import Path

import discord

ASSET_DIR = Path(__file__).resolve().parent / "assets"

PANEL_BANNER = "panel_banner.png"
TRADE_BANNER = "trade_banner.png"
TICKET_BANNER = "ticket_banner.png"
TRADE_ICON = "trade_icon.png"
VOUCHED_BADGE = "vouched_badge.png"
BANNERS = (PANEL_BANNER, TRADE_BANNER, TICKET_BANNER)
ICONS = (TRADE_ICON, VOUCHED_BADGE)
# Everything Bread attaches that is decoration, not conversation (kept out of transcripts).
DECORATION = BANNERS + ICONS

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


def icon_ref(status: str) -> str:
    """The thumbnail for a trade post: the vouched badge once it is completed."""
    return f"attachment://{VOUCHED_BADGE if status == 'COMPLETED' else TRADE_ICON}"


def message_files(name: str, custom_url: str | None = None) -> list[discord.File]:
    """Files for a trade post, ticket or DM: the banner (unless the server has its own)
    plus both icons, so a later edit can switch the thumbnail without re-uploading."""
    return banner_files(name, custom_url) + [banner_file(icon) for icon in ICONS]
