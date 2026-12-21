"""Item catalog and /setup commands. Admins and the staff role only."""

import asyncio
import logging
import sqlite3
from collections.abc import Sequence
from urllib.parse import parse_qs, urlparse

import discord
from discord import app_commands
from discord.ext import commands

import branding
from config import GuildSettings

log = logging.getLogger("bread.admin")

# The Create Trade button's custom_id. The handler lives in cogs/trades.py.
CREATE_TRADE_CUSTOM_ID = "bread:create_trade"
BANNER_SETTING = "banner_url"
PANEL_MESSAGE_SETTING = "panel_message_id"

MAX_NAME_LENGTH = 100
MAX_IMPORT_BYTES = 1_000_000
MAX_IMPORT_LINES = 10_000
MAX_ERRORS_SHOWN = 10
PAGE_SIZE = 15
EMBED_COLOR = branding.COLOR


def is_staff_or_admin(interaction: discord.Interaction) -> bool:
    """Server administrators, plus members with this server's staff role once it's set up."""
    user = interaction.user
    if interaction.guild_id is None or not isinstance(user, discord.Member):
        return False
    if user.guild_permissions.administrator:
        return True
    settings = interaction.client.settings_for(interaction.guild_id)
    return settings is not None and any(role.id == settings.staff_role_id for role in user.roles)


def is_server_manager(interaction: discord.Interaction) -> bool:
    """Who may run /setup start: administrators and anyone with Manage Server."""
    user = interaction.user
    if interaction.guild_id is None or not isinstance(user, discord.Member):
        return False
    perms = user.guild_permissions
    return perms.administrator or perms.manage_guild


NOT_SET_UP = (
    "Bread isn't set up in this server yet. An administrator needs to run **`/setup start`**."
)


staff_only = app_commands.check(is_staff_or_admin)
manager_only = app_commands.check(is_server_manager)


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
        name="setup", description="Set up and manage Bread", guild_only=True
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.db = bot.db
        self._setup_locks: dict[int, asyncio.Lock] = {}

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

    # -- /setup start: builds everything

    @setup_group.command(
        name="start", description="Build Bread's categories, channels and staff role"
    )
    @app_commands.describe(
        staff_role="An existing role to use as staff. Leave empty and Bread creates one."
    )
    @manager_only
    async def start(
        self, interaction: discord.Interaction, staff_role: discord.Role | None = None
    ) -> None:
        guild = interaction.guild
        lock = self._setup_locks.setdefault(guild.id, asyncio.Lock())
        if lock.locked():
            await interaction.response.send_message(
                "Setup is already running. Give it a moment.", ephemeral=True
            )
            return
        async with lock:
            await interaction.response.defer(ephemeral=True, thinking=True)
            await self._run_setup(interaction, guild, staff_role)

    async def _remembered(self, guild: discord.Guild, key: str, kind: type):
        """The channel or role saved under key, if it still exists. Renames don't matter."""
        raw = await self.db.get_setting(guild.id, key)
        if not raw or not raw.isdecimal():
            return None
        found = guild.get_role(int(raw)) if kind is discord.Role else guild.get_channel(int(raw))
        return found if isinstance(found, kind) else None

    async def _remember(self, guild: discord.Guild, key: str, obj) -> None:
        """Save progress as we go, so a setup that fails halfway resumes where it stopped."""
        await self.db.set_setting(guild.id, key, str(obj.id))

    async def _run_setup(
        self, interaction: discord.Interaction, guild: discord.Guild, chosen_role: discord.Role | None
    ) -> None:
        me = guild.me
        perms = me.guild_permissions
        missing = [
            label
            for label, ok in (
                ("Manage Channels", perms.manage_channels),
                ("Manage Roles", perms.manage_roles),
                ("View Channels", perms.view_channel),
                ("Send Messages", perms.send_messages),
                ("Embed Links", perms.embed_links),
                ("Attach Files", perms.attach_files),
                ("Read Message History", perms.read_message_history),
            )
            if not ok
        ]
        if missing:
            await interaction.followup.send(
                "I can't build the setup yet. I'm missing these permissions: "
                + ", ".join(f"**{m}**" for m in missing)
                + ". Re-invite me with the full permissions, or grant them to my role, "
                "then run `/setup start` again.",
                ephemeral=True,
            )
            return

        created: list[str] = []
        reused: list[str] = []

        async def get_or_make(key, kind, label, make):
            found = await self._remembered(guild, key, kind)
            if found is not None:
                reused.append(label)
                return found
            obj = await make()
            await self._remember(guild, key, obj)
            created.append(label)
            return obj

        bot_access = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            embed_links=True,
            attach_files=True,
            read_message_history=True,
            manage_channels=True,
        )
        read_only = discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=False,
            add_reactions=False,
            create_public_threads=False,
            create_private_threads=False,
            send_messages_in_threads=False,
        )

        try:
            if chosen_role is not None:
                if chosen_role.is_default() or chosen_role.managed:
                    await interaction.followup.send(
                        "Pick a normal role for staff, not @everyone or a bot's role.",
                        ephemeral=True,
                    )
                    return
                staff = chosen_role
                await self._remember(guild, "staff_role_id", staff)
                reused.append(f"Staff role: {staff.mention}")
            else:
                staff = await get_or_make(
                    "staff_role_id",
                    discord.Role,
                    "Staff role",
                    lambda: guild.create_role(
                        name="Bread Staff",
                        colour=EMBED_COLOR,
                        mentionable=True,
                        reason="Bread setup: staff role",
                    ),
                )

            trade_category = await get_or_make(
                "trade_category_id",
                discord.CategoryChannel,
                "Category A",
                lambda: guild.create_category(
                    "🍞 Trading",
                    overwrites={guild.default_role: read_only, me: bot_access},
                    reason="Bread setup: trading category",
                ),
            )
            panel_channel = await get_or_make(
                "panel_channel_id",
                discord.TextChannel,
                "Trade panel channel",
                lambda: guild.create_text_channel(
                    "trade-panel",
                    category=trade_category,
                    topic="Press Create Trade to post a listing.",
                    overwrites={guild.default_role: read_only, me: bot_access},
                    reason="Bread setup: trade panel",
                ),
            )
            trade_channel = await get_or_make(
                "trade_channel_id",
                discord.TextChannel,
                "Trade channel",
                lambda: guild.create_text_channel(
                    "trades",
                    category=trade_category,
                    topic="Live trade listings. Press Accept on one to open a private ticket.",
                    overwrites={guild.default_role: read_only, me: bot_access},
                    reason="Bread setup: trade listings",
                ),
            )
            private = discord.PermissionOverwrite(view_channel=False)
            staff_access = discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                attach_files=True,
                embed_links=True,
            )
            ticket_category = await get_or_make(
                "ticket_category_id",
                discord.CategoryChannel,
                "Category B",
                lambda: guild.create_category(
                    "🎫 Trade Tickets",
                    overwrites={guild.default_role: private, staff: staff_access, me: bot_access},
                    reason="Bread setup: ticket category",
                ),
            )
            log_channel = await get_or_make(
                "log_channel_id",
                discord.TextChannel,
                "Log channel",
                lambda: guild.create_text_channel(
                    "bread-logs",
                    category=ticket_category,
                    topic="Transcripts, reports and bans. Staff only.",
                    overwrites={guild.default_role: private, staff: staff_access, me: bot_access},
                    reason="Bread setup: staff log",
                ),
            )
        except discord.Forbidden:
            log.warning("Setup forbidden in guild %s", guild.id, exc_info=True)
            await interaction.followup.send(
                "Discord refused one of my requests. Make sure my role has **Manage Channels** "
                "and **Manage Roles**, then run `/setup start` again. I'll pick up where I stopped.",
                ephemeral=True,
            )
            return
        except discord.HTTPException:
            log.warning("Setup failed in guild %s", guild.id, exc_info=True)
            await interaction.followup.send(
                "Discord returned an error while I was building. Run `/setup start` again, "
                "I'll pick up where I stopped.",
                ephemeral=True,
            )
            return

        settings = GuildSettings(
            guild_id=guild.id,
            trade_category_id=trade_category.id,
            panel_channel_id=panel_channel.id,
            trade_channel_id=trade_channel.id,
            ticket_category_id=ticket_category.id,
            staff_role_id=staff.id,
            log_channel_id=log_channel.id,
        )
        await self.bot.save_settings(settings)

        panel_link = await self._post_panel(guild, settings)

        done = discord.Embed(
            title="🍞 Bread is ready",
            description=(
                "Everything is built and saved. You can **rename or move** any channel or "
                "category, Bread keeps track of them by ID."
            ),
            color=EMBED_COLOR,
        )
        done.add_field(
            name="🏷️ Category A · trading",
            value=f"{trade_category.mention}\n{panel_channel.mention} · panel\n{trade_channel.mention} · listings",
            inline=True,
        )
        done.add_field(
            name="🎫 Category B · tickets",
            value=f"{ticket_category.mention}\n{log_channel.mention} · staff log",
            inline=True,
        )
        done.add_field(name="🛡️ Staff role", value=staff.mention, inline=True)
        if created or reused:
            done.add_field(
                name="This run",
                value="\n".join(
                    [f"✅ Created: {', '.join(created)}" if created else ""]
                    + [f"♻️ Kept: {', '.join(reused)}" if reused else ""]
                ).strip(),
                inline=False,
            )
        done.add_field(
            name="Next steps",
            value=(
                f"1. Give {staff.mention} to your moderators.\n"
                "2. Fill the catalog with `/item add` or `/item import`.\n"
                + (f"3. Your panel is live: {panel_link}" if panel_link else
                   "3. I couldn't post the panel. Run `/setup panel`.")
            ),
            inline=False,
        )
        done.set_footer(text=branding.FOOTER)
        await interaction.followup.send(embed=done, ephemeral=True)

    # -- the panel

    def panel_embed(self, guild: discord.Guild, settings: GuildSettings, banner: str | None):
        """The Create Trade panel: an intro, the four steps full width, then three equal columns."""
        e = branding.emoji
        embed = discord.Embed(
            title="Bread Trading Hub",
            description=(
                "Swap items safely with other members.\n"
                "Every trade happens in a **private ticket**, and every trader builds a **reputation**."
            ),
            color=EMBED_COLOR,
        )
        embed.add_field(
            name=f"{e('trade')} How it works",
            value=(
                "**1.** Press **Create Trade** and fill it in\n"
                f"**2.** Your listing appears in <#{settings.trade_channel_id}>\n"
                "**3.** Someone accepts and a private ticket opens\n"
                "**4.** Make the exchange, then **vouch** for each other"
            ),
            inline=False,
        )
        # Three columns with three short lines each, so they stay level.
        embed.add_field(
            name=f"{e('shield')} Stay safe",
            value="Trade in tickets only\nCall Staff if unsure\nNever trade in DMs",
            inline=True,
        )
        embed.add_field(
            name=f"{e('calendar')} Limits",
            value="5 listings each\nLast 7 days\n2 minutes between posts",
            inline=True,
        )
        embed.add_field(
            name=f"{e('star')} Reputation",
            value="`/profile`\n`/leaderboard`\n`/search`",
            inline=True,
        )
        embed.set_image(url=branding.banner_ref(branding.PANEL_BANNER, banner))
        if self.bot.user is not None:
            embed.set_thumbnail(url=self.bot.user.display_avatar.url)
        embed.set_footer(text=f"{branding.FOOTER} · Press the button below to start")
        return embed

    async def _post_panel(self, guild: discord.Guild, settings: GuildSettings) -> str | None:
        """Post (or replace) the Create Trade panel. Returns its link, or None on failure."""
        channel = guild.get_channel(settings.panel_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return None
        perms = channel.permissions_for(guild.me)
        if not (perms.view_channel and perms.send_messages and perms.embed_links and perms.attach_files):
            return None
        banner = await self.db.get_setting(guild.id, BANNER_SETTING)
        view = discord.ui.View(timeout=None)
        view.add_item(
            discord.ui.Button(
                label="Create Trade",
                emoji="🍞",
                style=discord.ButtonStyle.success,
                custom_id=CREATE_TRADE_CUSTOM_ID,
            )
        )
        try:
            message = await channel.send(
                embed=self.panel_embed(guild, settings, banner),
                view=view,
                files=branding.banner_files(branding.PANEL_BANNER, banner),
            )
        except discord.HTTPException:
            log.warning("Could not post the panel in guild %s", guild.id, exc_info=True)
            return None
        finally:
            # Clicks are routed by custom_id in cogs/trades.py, so don't track this view.
            view.stop()
        # Replace the previous panel so there is only ever one.
        old_id = await self.db.get_setting(guild.id, PANEL_MESSAGE_SETTING)
        if old_id and old_id.isdecimal() and int(old_id) != message.id:
            try:
                await channel.get_partial_message(int(old_id)).delete()
            except discord.HTTPException:
                pass
        await self.db.set_setting(guild.id, PANEL_MESSAGE_SETTING, str(message.id))
        return message.jump_url

    @setup_group.command(name="panel", description="Post the Create Trade panel again")
    @staff_only
    async def panel(self, interaction: discord.Interaction) -> None:
        settings = self.bot.settings_for(interaction.guild_id)
        if settings is None:
            await interaction.response.send_message(NOT_SET_UP, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        channel = interaction.guild.get_channel(settings.panel_channel_id)
        if not isinstance(channel, discord.TextChannel):
            await interaction.followup.send(
                "I can't find the panel channel any more. Run **`/setup start`** and I'll rebuild it.",
                ephemeral=True,
            )
            return
        perms = channel.permissions_for(interaction.guild.me)
        needed = {
            "View Channel": perms.view_channel,
            "Send Messages": perms.send_messages,
            "Embed Links": perms.embed_links,
            "Attach Files": perms.attach_files,
        }
        missing = [name for name, allowed in needed.items() if not allowed]
        if missing:
            await interaction.followup.send(
                f"I'm missing these permissions in {channel.mention}: {', '.join(missing)}.",
                ephemeral=True,
            )
            return
        link = await self._post_panel(interaction.guild, settings)
        if link is None:
            await interaction.followup.send(
                "I couldn't post the panel. Please try again.", ephemeral=True
            )
            return
        await interaction.followup.send(f"Panel posted: {link}", ephemeral=True)

    @setup_group.command(name="banner", description="Use your own banner image for Bread's embeds")
    @app_commands.describe(
        url="A direct https:// link to an image, or the word default to go back to Bread's own"
    )
    @staff_only
    async def banner(self, interaction: discord.Interaction, url: str) -> None:
        url = url.strip()
        if url.lower() == "default":
            await self.db.set_setting(interaction.guild_id, BANNER_SETTING, "")
            await interaction.response.send_message(
                "Back to Bread's own banners. New posts and panels use them. Run `/setup panel` "
                "to refresh the panel.",
                ephemeral=True,
            )
            return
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
        message = (
            "Banner saved for new posts. Run `/setup panel` to refresh the panel. "
            "If you don't see it below, the link isn't a direct image link. "
            "Type `default` to go back to Bread's own banners."
        )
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
