"""Search, my trades, wishlists, reports, trade bans, server stats and listing expiry.

- Listings expire 7 days after posting (trades.expires_at). A background sweep moves OPEN
  trades past their expiry to EXPIRED and re-renders their posts. The sweep runs as soon
  as the bot is ready, so listings that ran out while it was offline are handled at startup.
  Trades in a ticket are never expired.
- Wishlist DMs go out from the "trade_posted" event that cogs/trades.py dispatches.
"""

import asyncio
import logging
import math
from collections.abc import Mapping, Sequence

import discord
from discord import app_commands
from discord.ext import commands, tasks

import branding
from cogs.admin import EMBED_COLOR, is_staff_or_admin, staff_only
from cogs.profiles import PagedView, completion_rate, format_rating
from cogs.trades import MAX_NAME, STATUS_LABELS, clean_item_name, in_guild, safe, tell

log = logging.getLogger("bread.extras")

SEARCH_PAGE_SIZE = 5
MYTRADES_PAGE_SIZE = 5
MIN_SEARCH_LENGTH = 2
ITEMS_SHOWN = 3  # per side, in a result line
ITEM_PREVIEW = 40

MAX_WISHLIST = 25
WISHLIST_DM_DELAY_SECONDS = 1.0  # between DMs, to stay clear of Discord's rate limits
MAX_WISHLIST_DMS = 100  # per posted trade

REPORT_COOLDOWN_SECONDS = 120
MAX_REPORT_REASON = 500
MAX_BAN_REASON = 300

EXPIRY_INTERVAL_MINUTES = 5

NO_PERMISSION = "You don't have permission to use this."


# ---------------------------------------------------------------- helpers


def jump_url(guild_id: int, trade: Mapping) -> str | None:
    if not trade["channel_id"] or not trade["message_id"]:
        return None
    return f"https://discord.com/channels/{guild_id}/{trade['channel_id']}/{trade['message_id']}"


def summarize(items: Sequence[Mapping], side: str) -> str:
    """'3× M4A1, 10× Gold (+2 more)' for one side of a trade, kept short."""
    chosen = sorted((i for i in items if i["side"] == side), key=lambda i: i["position"])
    if not chosen:
        return "—"
    parts = []
    for item in chosen[:ITEMS_SHOWN]:
        name = safe(item["name"])
        if len(name) > ITEM_PREVIEW:
            name = name[: ITEM_PREVIEW - 1].rstrip() + "…"
        parts.append(f"{item['quantity']:,}× {name}")
    extra = len(chosen) - ITEMS_SHOWN
    return ", ".join(parts) + (f" (+{extra} more)" if extra > 0 else "")


def trade_line(
    guild_id: int,
    trade: Mapping,
    items: Sequence[Mapping],
    *,
    term: str | None = None,
    viewer_id: int | None = None,
) -> str:
    """Two lines describing a trade, for search results and /mytrades."""
    status = STATUS_LABELS.get(trade["status"], trade["status"])
    url = jump_url(guild_id, trade)
    head = f"**#{trade['id']}** · <@{trade['poster_id']}> · {status}"
    if viewer_id is not None:
        head += " · you posted it" if trade["poster_id"] == viewer_id else " · you accepted it"
    if term:
        needle = term.casefold()
        sides = {i["side"] for i in items if needle in i["name"].casefold()}
        if sides == {"OFFER", "REQUEST"}:
            head += " · offers and wants it"
        elif sides == {"OFFER"}:
            head += " · offers it"
        elif sides == {"REQUEST"}:
            head += " · wants it"
    if url:
        head += f" · [jump]({url})"
    return f"{head}\n🎁 {summarize(items, 'OFFER')}  →  🔎 {summarize(items, 'REQUEST')}"


def page_count(total: int, size: int) -> int:
    return max(1, math.ceil(total / size))


async def item_suggestions(interaction: discord.Interaction, current: str):
    names = await interaction.client.db.item_name_suggestions(interaction.guild_id, current.strip())
    return [app_commands.Choice(name=n[:100], value=n[:100]) for n in names]


async def wishlist_suggestions(interaction: discord.Interaction, current: str):
    names = await interaction.client.db.wishlist_suggestions(
        interaction.guild_id, interaction.user.id, current.strip()
    )
    return [app_commands.Choice(name=n[:100], value=n[:100]) for n in names]


# ---------------------------------------------------------------- cog


class Extras(commands.Cog):
    wishlist_group = app_commands.Group(
        name="wishlist",
        description="Get a DM when someone posts a trade offering an item you want",
        guild_only=True,
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.db = bot.db

    @property
    def trades(self):
        return self.bot.get_cog("Trades")

    async def cog_load(self) -> None:
        self.expiry_loop.start()

    async def cog_unload(self) -> None:
        self.expiry_loop.cancel()

    async def _log(
        self, guild_id: int, text: str | None = None, embed: discord.Embed | None = None
    ) -> bool:
        """Write to the server's log channel. True if it was delivered."""
        channel = self.bot.log_channel_for(guild_id)
        if channel is None:
            log.warning("Guild %s has no log channel I can see", guild_id)
            return False
        try:
            await channel.send(text, embed=embed, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.warning("Could not write to the log channel", exc_info=True)
            return False
        return True

    # -- /search

    @app_commands.command(name="search", description="Find open trades offering or requesting an item")
    @app_commands.describe(item="Part of the item's name")
    @app_commands.autocomplete(item=item_suggestions)
    @app_commands.guild_only()
    async def search(
        self, interaction: discord.Interaction, item: app_commands.Range[str, 1, MAX_NAME]
    ) -> None:
        await self.run_search(interaction, item)

    async def run_search(self, interaction: discord.Interaction, raw_item: str) -> None:
        if not in_guild(interaction):
            await tell(interaction, "You can only search inside the server.")
            return
        try:
            term = clean_item_name(raw_item)
        except ValueError as exc:
            await tell(interaction, str(exc))
            return
        if len(term) < MIN_SEARCH_LENGTH:
            await tell(interaction, f"Type at least {MIN_SEARCH_LENGTH} characters to search for.")
            return
        guild_id = interaction.guild_id

        async def source(page: int) -> tuple[discord.Embed, int]:
            rows, total = await self.db.search_open_trades(
                guild_id, term, SEARCH_PAGE_SIZE, page * SEARCH_PAGE_SIZE
            )
            items = await self.db.items_for_trades([r["id"] for r in rows])
            embed = discord.Embed(title=f"🔍 Open trades for “{safe(term)}”", color=EMBED_COLOR)
            if total == 0:
                embed.description = "No open trades offer or request that. Try a shorter name."
                return embed, 1
            count = page_count(total, SEARCH_PAGE_SIZE)
            embed.description = "\n\n".join(
                trade_line(guild_id, r, items[r["id"]], term=term) for r in rows
            ) or "Nothing on this page."
            embed.set_footer(text=f"Page {min(page, count - 1) + 1}/{count} · {total} trades")
            return embed, count

        await PagedView(interaction.user.id, source).start(interaction, ephemeral=True)

    # -- /mytrades

    @app_commands.command(name="mytrades", description="List your trades")
    @app_commands.guild_only()
    async def mytrades(self, interaction: discord.Interaction) -> None:
        await self.show_mytrades(interaction)

    async def show_mytrades(self, interaction: discord.Interaction) -> None:
        if not in_guild(interaction):
            await tell(interaction, "You can only use this inside the server.")
            return
        guild_id, user_id = interaction.guild_id, interaction.user.id

        async def source(page: int) -> tuple[discord.Embed, int]:
            rows, total = await self.db.user_trades(
                guild_id, user_id, MYTRADES_PAGE_SIZE, page * MYTRADES_PAGE_SIZE
            )
            items = await self.db.items_for_trades([r["id"] for r in rows])
            embed = discord.Embed(title="📋 Your trades", color=EMBED_COLOR)
            if total == 0:
                embed.description = "You have no trades yet. Press **Create Trade** to post one!"
                return embed, 1
            count = page_count(total, MYTRADES_PAGE_SIZE)
            embed.description = "\n\n".join(
                trade_line(guild_id, r, items[r["id"]], viewer_id=user_id) for r in rows
            ) or "Nothing on this page."
            embed.set_footer(text=f"Page {min(page, count - 1) + 1}/{count} · {total} trades")
            return embed, count

        await PagedView(user_id, source).start(interaction, ephemeral=True)

    # -- /wishlist

    @wishlist_group.command(name="add", description="Get a DM when this item is offered")
    @app_commands.describe(item="The item's name")
    @app_commands.autocomplete(item=item_suggestions)
    async def wishlist_add(
        self, interaction: discord.Interaction, item: app_commands.Range[str, 1, MAX_NAME]
    ) -> None:
        if not in_guild(interaction):
            await tell(interaction, "You can only use this inside the server.")
            return
        try:
            name = clean_item_name(item)
        except ValueError as exc:
            await tell(interaction, str(exc))
            return
        outcome = await self.db.wishlist_add(
            interaction.guild_id, interaction.user.id, name, MAX_WISHLIST
        )
        if outcome == "exists":
            await tell(interaction, f"**{safe(name)}** is already on your wishlist.")
        elif outcome == "full":
            await tell(
                interaction,
                f"Your wishlist is full ({MAX_WISHLIST} items). Remove one with `/wishlist remove`.",
            )
        else:
            await tell(
                interaction,
                f"Added **{safe(name)}**. I'll DM you when someone posts a trade offering it. "
                "Allow DMs from server members so I can reach you.",
            )

    @wishlist_group.command(name="remove", description="Stop watching for an item")
    @app_commands.describe(item="The item to remove")
    @app_commands.autocomplete(item=wishlist_suggestions)
    async def wishlist_remove(
        self, interaction: discord.Interaction, item: app_commands.Range[str, 1, MAX_NAME]
    ) -> None:
        if not in_guild(interaction):
            await tell(interaction, "You can only use this inside the server.")
            return
        try:
            name = clean_item_name(item)
        except ValueError as exc:
            await tell(interaction, str(exc))
            return
        if await self.db.wishlist_remove(interaction.guild_id, interaction.user.id, name):
            await tell(interaction, f"Removed **{safe(name)}** from your wishlist.")
        else:
            await tell(interaction, f"**{safe(name)}** isn't on your wishlist.")

    @wishlist_group.command(name="list", description="Show your wishlist")
    async def wishlist_list(self, interaction: discord.Interaction) -> None:
        if not in_guild(interaction):
            await tell(interaction, "You can only use this inside the server.")
            return
        rows = await self.db.wishlist_list(interaction.guild_id, interaction.user.id)
        if not rows:
            await tell(
                interaction, "Your wishlist is empty. Add something with `/wishlist add`."
            )
            return
        embed = discord.Embed(
            title="⭐ Your wishlist",
            description="\n".join(f"• {safe(r['item_name'])}" for r in rows),
            color=EMBED_COLOR,
        )
        embed.set_footer(text=f"{len(rows)}/{MAX_WISHLIST} items")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def _member(self, guild: discord.Guild, user_id: int) -> discord.Member | None:
        member = guild.get_member(user_id)
        if member is not None:
            return member
        try:
            return await guild.fetch_member(user_id)
        except discord.HTTPException:  # NotFound (left the server) or a Discord error
            return None

    @commands.Cog.listener()
    async def on_trade_posted(self, trade_id: int) -> None:
        try:
            await self.notify_wishlists(trade_id)
        except Exception:
            log.exception("Wishlist notifications for trade %s failed", trade_id)

    async def notify_wishlists(self, trade_id: int) -> int:
        """DM everyone whose wishlist matches an item the trade offers. Returns how many
        DMs were delivered. Someone who has DMs closed, left the server or can't be
        reached is skipped, and never stops the others from being told."""
        trade = await self.db.get_trade(trade_id)
        if trade is None or trade["status"] != "OPEN":
            return 0
        wanted: dict[int, list[str]] = {}
        for row in await self.db.wishlist_matches(trade_id):
            names = wanted.setdefault(row["user_id"], [])
            if row["name"] not in names:
                names.append(row["name"])
        guild = self.bot.get_guild(trade["guild_id"])
        if not wanted or guild is None:
            return 0

        embed = None
        custom_banner = None
        if self.trades is not None:
            embed = await self.trades.trade_embed(trade, await self.db.get_trade_items(trade_id))
            custom_banner = await self.trades.custom_banner(trade["guild_id"])
        url = jump_url(trade["guild_id"], trade)
        delivered = 0
        recipients = list(wanted.items())[:MAX_WISHLIST_DMS]
        for index, (user_id, names) in enumerate(recipients):
            if index:
                await asyncio.sleep(WISHLIST_DM_DELAY_SECONDS)
            current = await self.db.get_trade(trade_id)
            if current is None or current["status"] != "OPEN":
                break  # it was taken or deleted while we were sending
            member = await self._member(guild, user_id)
            if member is None or member.bot:
                continue
            listed = ", ".join(f"**{safe(n)}**" for n in names)
            text = f"🍞 Something on your wishlist was just posted: {listed}."
            if url:
                text += f"\n{url}"
            text += "\n*Stop these with `/wishlist remove`.*"
            try:
                # A File can only be sent once, so each DM gets its own copy of the banner.
                files = branding.message_files(branding.TRADE_BANNER, custom_banner) if embed else []
                await member.send(
                    text,
                    embed=embed,
                    files=files,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.Forbidden:
                log.info("Wishlist DM skipped: user %s has DMs closed", user_id)
            except discord.HTTPException:
                log.warning("Wishlist DM to %s failed", user_id, exc_info=True)
            else:
                delivered += 1
        return delivered

    # -- /report

    @app_commands.command(name="report", description="Report a member to staff")
    @app_commands.describe(member="Who you're reporting", reason="What happened")
    @app_commands.guild_only()
    async def report(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        reason: app_commands.Range[str, 1, MAX_REPORT_REASON],
    ) -> None:
        await self.send_report(interaction, member, reason)

    async def send_report(
        self, interaction: discord.Interaction, member: discord.Member, raw_reason: str
    ) -> None:
        if not in_guild(interaction):
            await tell(interaction, "You can only report inside the server.")
            return
        if member.id == interaction.user.id:
            await tell(interaction, "You can't report yourself.")
            return
        if member.bot:
            await tell(interaction, "Bots can't be reported. Tell staff if something's wrong with one.")
            return
        reason = " ".join(raw_reason.split())
        if not reason:
            await tell(interaction, "Please say what happened.")
            return
        if len(reason) > MAX_REPORT_REASON:
            await tell(interaction, f"Reasons can be at most {MAX_REPORT_REASON} characters.")
            return
        if self.bot.log_channel_for(interaction.guild_id) is None:
            log.error("Can't deliver a report: guild %s has no log channel I can see", interaction.guild_id)
            await tell(interaction, "I can't reach staff right now. Please tell them directly.")
            return
        wait = await self.db.acquire_cooldown(
            interaction.guild_id, interaction.user.id, "report", REPORT_COOLDOWN_SECONDS
        )
        if wait:
            await tell(interaction, f"Please wait {wait} seconds before sending another report.")
            return

        embed = discord.Embed(title="🚩 New report", color=discord.Color.red())
        embed.add_field(
            name="Reporter", value=f"{interaction.user.mention} ({interaction.user.id})", inline=True
        )
        embed.add_field(name="Reported", value=f"{member.mention} ({member.id})", inline=True)
        embed.add_field(name="Reason", value=discord.utils.escape_mentions(reason), inline=False)
        if interaction.channel_id:
            embed.add_field(name="Sent from", value=f"<#{interaction.channel_id}>", inline=True)
        embed.timestamp = discord.utils.utcnow()
        if not await self._log(interaction.guild_id, embed=embed):
            await self.db.clear_cooldown(interaction.guild_id, interaction.user.id, "report")
            await tell(interaction, "I couldn't send your report. Please try again in a moment.")
            return
        await tell(interaction, "✅ Your report was sent to staff. Thank you.")

    # -- /tradeban and /tradeunban

    def _is_staff_member(self, guild_id: int, member: discord.Member) -> bool:
        settings = self.bot.settings_for(guild_id)
        return member.guild_permissions.administrator or (
            settings is not None and any(role.id == settings.staff_role_id for role in member.roles)
        )

    @app_commands.command(name="tradeban", description="Ban someone from trading (staff only)")
    @app_commands.describe(user="Who to ban", reason="Why (shown in the log)")
    @app_commands.guild_only()
    @staff_only
    async def tradeban(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        reason: app_commands.Range[str, 0, MAX_BAN_REASON] = "",
    ) -> None:
        await self.ban(interaction, user, reason)

    @app_commands.command(name="tradeunban", description="Lift a trade ban (staff only)")
    @app_commands.describe(user="Who to unban")
    @app_commands.guild_only()
    @staff_only
    async def tradeunban(self, interaction: discord.Interaction, user: discord.User) -> None:
        await self.unban(interaction, user)

    async def ban(
        self, interaction: discord.Interaction, user: discord.User, raw_reason: str = ""
    ) -> None:
        # Checked again here, not only by the command's decorator.
        if not is_staff_or_admin(interaction):
            await tell(interaction, NO_PERMISSION)
            return
        if user.id == interaction.user.id:
            await tell(interaction, "You can't trade-ban yourself.")
            return
        if user.bot:
            await tell(interaction, "Bots don't trade, so there's nothing to ban.")
            return
        member = interaction.guild.get_member(user.id) if interaction.guild else None
        if member is not None and self._is_staff_member(interaction.guild_id, member):
            await tell(interaction, "That person is staff. Remove their staff role first.")
            return
        reason = " ".join(raw_reason.split())[:MAX_BAN_REASON]
        guild_id = interaction.guild_id
        if not await self.db.ban_user(guild_id, user.id, interaction.user.id, reason):
            await tell(interaction, f"<@{user.id}> is already banned from trading.")
            return

        # A banned member's open listings come down, so nobody can accept them.
        removed = 0
        for trade in await self.db.open_trades_by_poster(guild_id, user.id):
            if await self.db.transition_trade(trade["id"], "OPEN", "DELETED"):
                removed += 1
                if self.trades is not None:
                    await self.trades.remove_post(trade["id"])
        in_tickets = len(await self.db.active_tickets_for_user(guild_id, user.id))

        message = f"🔨 <@{user.id}> is banned from trading."
        if removed:
            message += f" {removed} open listing(s) were removed."
        if in_tickets:
            message += (
                f" They're in {in_tickets} active ticket(s), which I left alone. "
                "Cancel them from the ticket if needed."
            )
        await tell(interaction, message)
        await self._log(
            guild_id,
            f"🔨 {interaction.user.mention} trade-banned <@{user.id}> ({user.id})"
            + (f": {safe(reason)}" if reason else ".")
        )

    async def unban(self, interaction: discord.Interaction, user: discord.User) -> None:
        if not is_staff_or_admin(interaction):
            await tell(interaction, NO_PERMISSION)
            return
        if not await self.db.unban_user(interaction.guild_id, user.id):
            await tell(interaction, f"<@{user.id}> isn't banned from trading.")
            return
        await tell(interaction, f"✅ <@{user.id}> can trade again.")
        await self._log(interaction.guild_id, f"✅ {interaction.user.mention} lifted the trade ban on <@{user.id}> ({user.id}).")

    # -- /stats

    @app_commands.command(name="stats", description="Trading stats for the whole server")
    @app_commands.guild_only()
    @app_commands.checks.cooldown(1, 30.0, key=lambda i: (i.guild_id, i.user.id))
    async def stats(self, interaction: discord.Interaction) -> None:
        await self.show_stats(interaction)

    async def show_stats(self, interaction: discord.Interaction) -> None:
        if not in_guild(interaction):
            await tell(interaction, "You can only use this inside the server.")
            return
        s = await self.db.server_stats(interaction.guild_id)
        embed = discord.Embed(title="📊 Trading stats", color=EMBED_COLOR)
        embed.add_field(name="Trades posted", value=f"{s['posted']:,}", inline=True)
        embed.add_field(name="Open now", value=f"{s['open']:,}", inline=True)
        embed.add_field(name="In a ticket", value=f"{s['in_ticket']:,}", inline=True)
        embed.add_field(name="Completed", value=f"{s['completed']:,}", inline=True)
        embed.add_field(name="Completed this week", value=f"{s['completed_this_week']:,}", inline=True)
        embed.add_field(
            name="Completion rate",
            value=completion_rate(s["tickets_completed"], s["tickets_cancelled"]),
            inline=True,
        )
        embed.add_field(name="Deleted", value=f"{s['deleted']:,}", inline=True)
        embed.add_field(name="Expired", value=f"{s['expired']:,}", inline=True)
        embed.add_field(name="Traders", value=f"{s['traders']:,}", inline=True)
        embed.add_field(name="Vouches", value=f"⭐ {s['vouches']:,}", inline=True)
        embed.add_field(name="Average rating", value=format_rating(s["avg_rating"]), inline=True)
        await interaction.response.send_message(embed=embed)

    # -- expiry

    async def sweep_expired(self) -> int:
        """Expire every open listing past its 7 days and re-render its post. Returns how many."""
        expired = await self.db.expire_due_trades()
        for trade_id in expired:
            try:
                if self.trades is not None:
                    await self.trades.refresh_post(trade_id)
            except Exception:
                log.exception("Could not update the post for expired trade %s", trade_id)
        if expired:
            log.info("Expired %d listing(s): %s", len(expired), expired)
        return len(expired)

    @tasks.loop(minutes=EXPIRY_INTERVAL_MINUTES)
    async def expiry_loop(self) -> None:
        try:
            await self.sweep_expired()
        except Exception:
            # An uncaught error would stop the loop for good.
            log.exception("Listing expiry sweep failed; will try again")

    @expiry_loop.before_loop
    async def _before_expiry_loop(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Extras(bot))
