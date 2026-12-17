"""Item catalog and /setup commands. Admins and the staff role only."""

import logging
import sqlite3
from collections.abc import Sequence
from urllib.parse import parse_qs, urlparse

import discord
from discord import app_commands
from discord.ext import commands

log = logging.getLogger("bread.admin")

# The Create Trade button's custom_id. The handler lives in cogs/trades.py.
CREATE_TRADE_CUSTOM_ID = "bread:create_trade"
BANNER_SETTING = "banner_url"

MAX_NAME_LENGTH = 100
MAX_IMPORT_BYTES = 1_000_000
MAX_IMPORT_LINES = 10_000
MAX_ERRORS_SHOWN = 10
PAGE_SIZE = 15
EMBED_COLOR = discord.Color(0xD9A05B)


def is_staff_or_admin(interaction: discord.Interaction) -> bool:
    config = interaction.client.config
    user = interaction.user
    if interaction.guild_id != config.guild_id or not isinstance(user, discord.Member):
        return False
    return user.guild_permissions.administrator or any(
        role.id == config.staff_role_id for role in user.roles
    )


staff_only = app_commands.check(is_staff_or_admin)


def clean_name(raw: str) -> str:
    """Normalize a catalog name. Raises ValueError with a user-facing message."""
    name = " ".join(raw.split())
    if not name:
        raise ValueError("Names can't be empty.")
    if len(name) > MAX_NAME_LENGTH:
        raise ValueError(f"Names can be at most {MAX_NAME_LENGTH} characters.")
    if ">" in name:
        raise ValueError("Names can't contain `>`, it's used to separate levels.")
    return name


def build_path(
    category: str, subcategory: str | None, item: str | None
) -> tuple[str, ...]:
    if item is not None and subcategory is None:
        raise ValueError("Pick a subcategory for that item.")
    return tuple(clean_name(p) for p in (category, subcategory, item) if p is not None)


def show_path(path: Sequence[str]) -> str:
    return " > ".join(discord.utils.escape_markdown(p) for p in path)


def parse_import(text: str) -> tuple[list[tuple[str, ...]], list[str]]:
    """Return (valid paths, error messages) for the contents of an import file."""
    paths: list[tuple[str, ...]] = []
    errors: list[str] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        parts = line.split(">")
        if len(parts) != 3:
            errors.append(f"Line {number}: expected `Category > Subcategory > Item`")
            continue
        try:
            paths.append(tuple(clean_name(p) for p in parts))
        except ValueError as exc:
            errors.append(f"Line {number}: {exc}")
    return paths, errors


class StaffView(discord.ui.View):
    """A short-lived view usable only by the staff member who opened it."""

    def __init__(self, owner_id: int) -> None:
        super().__init__(timeout=180)
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id and is_staff_or_admin(interaction):
            return True
        await interaction.response.send_message(
            "You don't have permission to use this.", ephemeral=True
        )
        return False

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        log.error("Error in %s", type(self).__name__, exc_info=error)
        message = "Something went wrong. Please try again in a moment."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            log.warning("Could not deliver error message to user", exc_info=True)


class CatalogPages(StaffView):
    def __init__(self, owner_id: int, title: str, names: list[str]) -> None:
        super().__init__(owner_id)
        self.title = title
        self.names = names
        self.page = 0
        self.page_count = max(1, -(-len(names) // PAGE_SIZE))
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.previous.disabled = self.page == 0
        self.next.disabled = self.page >= self.page_count - 1

    def embed(self) -> discord.Embed:
        start = self.page * PAGE_SIZE
        lines = [
            f"{i}. {discord.utils.escape_markdown(name)}"
            for i, name in enumerate(self.names[start : start + PAGE_SIZE], start + 1)
        ]
        embed = discord.Embed(
            title=self.title[:256],
            description="\n".join(lines) or "Nothing here yet.",
            color=EMBED_COLOR,
        )
        embed.set_footer(
            text=f"Page {self.page + 1}/{self.page_count} • {len(self.names)} total"
        )
        return embed

    async def _show(self, interaction: discord.Interaction, page: int) -> None:
        self.page = min(max(page, 0), self.page_count - 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.embed(), view=self)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._show(interaction, self.page - 1)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await self._show(interaction, self.page + 1)


class ConfirmRemove(StaffView):
    def __init__(self, owner_id: int, entry_id: int, label: str) -> None:
        super().__init__(owner_id)
        self.entry_id = entry_id
        self.label = label

    @discord.ui.button(label="Remove", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.stop()
        removed = await interaction.client.db.catalog_remove(
            interaction.guild_id, self.entry_id
        )
        message = f"Removed **{self.label}**." if removed else "That entry is already gone."
        await interaction.response.edit_message(content=message, view=None)

    @discord.ui.button(label="Keep it", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content="Nothing was removed.", view=None)


async def _suggest(
    interaction: discord.Interaction, parents: Sequence[str | None], current: str
) -> list[app_commands.Choice[str]]:
    if not is_staff_or_admin(interaction) or any(not p for p in parents):
        return []
    db = interaction.client.db
    parent_id = None
    if parents:
        parent = await db.catalog_find(
            interaction.guild_id, [" ".join(p.split()) for p in parents]
        )
        if parent is None:
            return []
        parent_id = parent["id"]
    rows = await db.catalog_children(interaction.guild_id, parent_id)
    needle = current.casefold()
    return [
        app_commands.Choice(name=r["name"], value=r["name"])
        for r in rows
        if needle in r["name"].casefold()
    ][:25]


async def category_suggestions(interaction: discord.Interaction, current: str):
    return await _suggest(interaction, [], current)


async def subcategory_suggestions(interaction: discord.Interaction, current: str):
    ns = interaction.namespace
    return await _suggest(interaction, [getattr(ns, "category", None)], current)


async def item_suggestions(interaction: discord.Interaction, current: str):
    ns = interaction.namespace
    return await _suggest(
        interaction, [getattr(ns, "category", None), getattr(ns, "subcategory", None)], current
    )


class Admin(commands.Cog):
    item_group = app_commands.Group(
        name="item", description="Manage the item catalog (staff only)", guild_only=True
    )
    setup_group = app_commands.Group(
        name="setup", description="Set up Bread (staff only)", guild_only=True
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.db = bot.db

    @item_group.command(name="add", description="Add a category, subcategory or item")
    @app_commands.describe(
        category="Category name (created if new)",
        subcategory="Subcategory name (created if new)",
        item="Item name",
    )
    @app_commands.autocomplete(
        category=category_suggestions, subcategory=subcategory_suggestions
    )
    @staff_only
    async def add(
        self,
        interaction: discord.Interaction,
        category: str,
        subcategory: str | None = None,
        item: str | None = None,
    ) -> None:
        try:
            path = build_path(category, subcategory, item)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        (created,) = await self.db.catalog_add_paths(interaction.guild_id, [path])
        verb = "Added" if created else "That already exists:"
        await interaction.response.send_message(
            f"{verb} **{show_path(path)}**", ephemeral=True
        )

    @item_group.command(name="rename", description="Rename a category, subcategory or item")
    @app_commands.describe(
        category="The category (or the one containing what you're renaming)",
        new_name="The new name",
        subcategory="Fill in to rename a subcategory, or an item inside it",
        item="Fill in to rename an item",
    )
    @app_commands.autocomplete(
        category=category_suggestions,
        subcategory=subcategory_suggestions,
        item=item_suggestions,
    )
    @staff_only
    async def rename(
        self,
        interaction: discord.Interaction,
        category: str,
        new_name: str,
        subcategory: str | None = None,
        item: str | None = None,
    ) -> None:
        try:
            path = build_path(category, subcategory, item)
            name = clean_name(new_name)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        entry = await self.db.catalog_find(interaction.guild_id, path)
        if entry is None:
            message = f"I couldn't find **{show_path(path)}**."
        else:
            try:
                renamed = await self.db.catalog_rename(interaction.guild_id, entry["id"], name)
            except sqlite3.IntegrityError:
                message = f"**{show_path((*path[:-1], name))}** already exists."
            else:
                message = (
                    f"Renamed **{show_path(path)}** to **{show_path((name,))}**."
                    if renamed
                    else "That entry was just removed."
                )
        await interaction.response.send_message(message, ephemeral=True)

    @item_group.command(name="remove", description="Remove a category, subcategory or item")
    @app_commands.describe(
        category="The category (or the one containing what you're removing)",
        subcategory="Fill in to remove a subcategory, or an item inside it",
        item="Fill in to remove an item",
    )
    @app_commands.autocomplete(
        category=category_suggestions,
        subcategory=subcategory_suggestions,
        item=item_suggestions,
    )
    @staff_only
    async def remove(
        self,
        interaction: discord.Interaction,
        category: str,
        subcategory: str | None = None,
        item: str | None = None,
    ) -> None:
        try:
            path = build_path(category, subcategory, item)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        entry = await self.db.catalog_find(interaction.guild_id, path)
        if entry is None:
            await interaction.response.send_message(
                f"I couldn't find **{show_path(path)}**.", ephemeral=True
            )
            return
        inside = await self.db.catalog_descendant_count(entry["id"])
        warning = f" This also removes the {inside} entries inside it." if inside else ""
        await interaction.response.send_message(
            f"Remove **{show_path(path)}**?{warning}",
            view=ConfirmRemove(interaction.user.id, entry["id"], show_path(path)),
            ephemeral=True,
        )

    @item_group.command(name="list", description="List the item catalog")
    @app_commands.describe(
        category="Show the subcategories in this category",
        subcategory="Show the items in this subcategory",
    )
    @app_commands.autocomplete(
        category=category_suggestions, subcategory=subcategory_suggestions
    )
    @staff_only
    async def list_entries(
        self,
        interaction: discord.Interaction,
        category: str | None = None,
        subcategory: str | None = None,
    ) -> None:
        if category is None and subcategory is not None:
            await interaction.response.send_message(
                "Pick a category for that subcategory.", ephemeral=True
            )
            return
        parent_id = None
        title = "Categories"
        if category is not None:
            try:
                path = build_path(category, subcategory, None)
            except ValueError as exc:
                await interaction.response.send_message(str(exc), ephemeral=True)
                return
            parent = await self.db.catalog_find(interaction.guild_id, path)
            if parent is None:
                await interaction.response.send_message(
                    f"I couldn't find **{show_path(path)}**.", ephemeral=True
                )
                return
            parent_id = parent["id"]
            title = " > ".join(path)
        rows = await self.db.catalog_children(interaction.guild_id, parent_id)
        view = CatalogPages(interaction.user.id, title, [r["name"] for r in rows])
        if view.page_count > 1:
            await interaction.response.send_message(
                embed=view.embed(), view=view, ephemeral=True
            )
        else:
            view.stop()
            await interaction.response.send_message(embed=view.embed(), ephemeral=True)

    @item_group.command(name="import", description="Import items from a .txt file")
    @app_commands.describe(file="A .txt with one line per item: Weapons > Assault > M4A1")
    @staff_only
    async def import_items(
        self, interaction: discord.Interaction, file: discord.Attachment
    ) -> None:
        if not file.filename.lower().endswith(".txt"):
            await interaction.response.send_message("Please upload a .txt file.", ephemeral=True)
            return
        if file.size > MAX_IMPORT_BYTES:
            await interaction.response.send_message(
                "That file is too big. The limit is 1 MB.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            text = (await file.read()).decode("utf-8-sig")
        except UnicodeDecodeError:
            await interaction.followup.send(
                "I couldn't read that file. Save it as UTF-8 text and try again.", ephemeral=True
            )
            return
        except discord.HTTPException:
            log.warning("Could not download import file", exc_info=True)
            await interaction.followup.send(
                "I couldn't download that file. Please try again.", ephemeral=True
            )
            return

        if len(text.splitlines()) > MAX_IMPORT_LINES:
            await interaction.followup.send(
                f"That file has more than {MAX_IMPORT_LINES:,} lines. Split it up.", ephemeral=True
            )
            return

        paths, errors = parse_import(text)
        results = await self.db.catalog_add_paths(interaction.guild_id, paths)
        added = sum(1 for created in results if created)
        lines = [
            "**Import finished**",
            f"Added: {added}",
            f"Already existed: {len(results) - added}",
            f"Skipped (bad lines): {len(errors)}",
        ]
        if errors:
            lines += ["", *errors[:MAX_ERRORS_SHOWN]]
            if len(errors) > MAX_ERRORS_SHOWN:
                lines.append(f"...and {len(errors) - MAX_ERRORS_SHOWN} more.")
        await interaction.followup.send("\n".join(lines), ephemeral=True)

    @setup_group.command(name="panel", description="Post the Create Trade panel")
    @staff_only
    async def panel(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        channel_id = self.bot.config.trade_channel_id
        channel = interaction.guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            await interaction.followup.send(
                "I can't find the trade channel. Check TRADE_CHANNEL_ID in .env.", ephemeral=True
            )
            return
        perms = channel.permissions_for(interaction.guild.me)
        needed = {
            "View Channel": perms.view_channel,
            "Send Messages": perms.send_messages,
            "Embed Links": perms.embed_links,
        }
        missing = [name for name, allowed in needed.items() if not allowed]
        if missing:
            await interaction.followup.send(
                f"I'm missing these permissions in {channel.mention}: {', '.join(missing)}.",
                ephemeral=True,
            )
            return

        embed = discord.Embed(
            title="🍞 Bread Trading",
            description="Got something to trade? Press **Create Trade** to post a listing.",
            color=EMBED_COLOR,
        )
        banner = await self.db.get_setting(interaction.guild_id, BANNER_SETTING)
        if banner:
            embed.set_image(url=banner)
        view = discord.ui.View(timeout=None)
        view.add_item(
            discord.ui.Button(
                label="Create Trade",
                style=discord.ButtonStyle.success,
                custom_id=CREATE_TRADE_CUSTOM_ID,
            )
        )
        message = await channel.send(embed=embed, view=view)
        # Clicks are routed by custom_id in cogs/trades.py, so don't track this view.
        view.stop()
        await interaction.followup.send(f"Panel posted: {message.jump_url}", ephemeral=True)

    @setup_group.command(name="banner", description="Set the banner image for trade posts")
    @app_commands.describe(url="A direct link to an image, starting with https://")
    @staff_only
    async def banner(self, interaction: discord.Interaction, url: str) -> None:
        url = url.strip()
        try:
            parsed = urlparse(url)
            valid = (
                parsed.scheme == "https"
                and bool(parsed.hostname)
                and len(url) <= 2000
                and not any(c.isspace() for c in url)
            )
        except ValueError:
            valid = False
        if not valid:
            await interaction.response.send_message(
                "That doesn't look like a valid link. It needs to start with `https://`.",
                ephemeral=True,
            )
            return
        await self.db.set_setting(interaction.guild_id, BANNER_SETTING, url)
        message = "Banner saved. If you don't see it below, the link isn't a direct image link."
        if parsed.hostname in {"cdn.discordapp.com", "media.discordapp.net"} and "ex" in parse_qs(
            parsed.query
        ):
            message += (
                "\n⚠️ This is a Discord attachment link. These expire, usually within a day. "
                "Host the image somewhere permanent (Imgur, for example) and set it again."
            )
        embed = discord.Embed(title="Banner preview", color=EMBED_COLOR)
        embed.set_image(url=url)
        await interaction.response.send_message(message, embed=embed, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Admin(bot))
