"""Member profiles and the leaderboard.

Everything here reads vouches through Database queries that only count vouches on
COMPLETED trades, so a pending or cancelled vouch never shows up.

Shared with cogs/extras.py: PagedView, a button-paged embed that re-reads its page
from the database on every click.
"""

import logging
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands

from cogs.admin import EMBED_COLOR
from cogs.trades import in_guild, report_error, safe, tell

log = logging.getLogger("bread.profiles")

LEADERBOARD_PAGE_SIZE = 10
RECENT_COMMENTS = 5
COMMENT_PREVIEW = 140
PAGER_TIMEOUT = 180

# (vouches needed, name, badge), best first. Per the spec: New 0, Trusted 5, Veteran 25,
# Elite 50, Legend 100.
RANKS: tuple[tuple[int, str, str], ...] = (
    (100, "Legend", "👑"),
    (50, "Elite", "💎"),
    (25, "Veteran", "🛡️"),
    (5, "Trusted", "✅"),
    (0, "New", "🌱"),
)
MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}


# ---------------------------------------------------------------- helpers


def rank_for(vouches: int) -> tuple[str, str]:
    """(name, badge) for a vouch count."""
    for needed, name, badge in RANKS:
        if vouches >= needed:
            return name, badge
    return RANKS[-1][1], RANKS[-1][2]  # a negative count can't happen; be safe anyway


def next_rank(vouches: int) -> tuple[str, int] | None:
    """(name, vouches needed in total) for the next rank up, or None at the top."""
    for needed, name, _ in reversed(RANKS):
        if needed > vouches:
            return name, needed
    return None


def format_rating(average: float | None) -> str:
    return "—" if average is None else f"{average:.1f} / 5"


def completion_rate(completed: int, cancelled: int) -> str:
    """Percent of finished trades that were completed, or — if there are none yet."""
    finished = completed + cancelled
    if finished == 0:
        return "—"
    return f"{int(100 * completed / finished + 0.5)}%"


def preview(text: str, limit: int = COMMENT_PREVIEW) -> str:
    text = safe(" ".join(text.split()))
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def build_profile_embed(
    member: discord.Member, stats: Mapping, comments: Sequence[Mapping]
) -> discord.Embed:
    name, badge = rank_for(stats["vouches"])
    embed = discord.Embed(title=f"{member.display_name}'s profile", color=EMBED_COLOR)
    embed.set_thumbnail(url=member.display_avatar.url)

    rank_text = f"{badge} **{name}**"
    upcoming = next_rank(stats["vouches"])
    if upcoming:
        rank_text += f"\nNext: {upcoming[0]} at {upcoming[1]} vouches"
    embed.add_field(name="Rank", value=rank_text, inline=True)
    embed.add_field(name="Vouches", value=f"⭐ {stats['vouches']}", inline=True)
    embed.add_field(name="Average rating", value=format_rating(stats["avg_rating"]), inline=True)
    embed.add_field(name="Completed trades", value=str(stats["completed"]), inline=True)
    embed.add_field(name="Cancelled trades", value=str(stats["cancelled"]), inline=True)
    embed.add_field(
        name="Completion rate",
        value=completion_rate(stats["completed"], stats["cancelled"]),
        inline=True,
    )
    embed.add_field(name="Active listings", value=str(stats["active_listings"]), inline=True)
    joined = getattr(member, "joined_at", None)
    embed.add_field(
        name="Joined the server",
        value=f"<t:{int(joined.timestamp())}:D>" if isinstance(joined, datetime) else "—",
        inline=True,
    )
    lines = [
        f"⭐ **{c['rating']}/5** from <@{c['voucher_id']}>"
        + (f": {preview(c['comment'])}" if c["comment"].strip() else "")
        for c in comments
    ]
    embed.add_field(
        name=f"Last {RECENT_COMMENTS} vouch comments" if lines else "Vouch comments",
        value="\n".join(lines) if lines else "No vouches yet.",
        inline=False,
    )
    return embed


# ---------------------------------------------------------------- paging


PageSource = Callable[[int], Awaitable[tuple[discord.Embed, int]]]


class PagedView(discord.ui.View):
    """Previous/Next buttons under an embed, usable only by whoever ran the command.

    source(page) returns (embed for that page, total page count) and is called on every
    click, so the page always reflects the database as it is now. If the data shrank and
    the page no longer exists, the last page is shown instead.
    """

    def __init__(self, owner_id: int, source: PageSource) -> None:
        super().__init__(timeout=PAGER_TIMEOUT)
        self.owner_id = owner_id
        self.source = source
        self.page = 0
        self.page_count = 1
        self._origin: discord.Interaction | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id and in_guild(interaction):
            return True
        await tell(interaction, "Only the person who ran the command can flip these pages.")
        return False

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await report_error(interaction, error)

    async def on_timeout(self) -> None:
        if self._origin is None:
            return
        try:
            await self._origin.edit_original_response(view=None)
        except discord.HTTPException:
            pass

    async def _fetch(self, page: int) -> discord.Embed:
        page = max(page, 0)
        embed, count = await self.source(page)
        if page > count - 1:
            page = max(count - 1, 0)
            embed, count = await self.source(page)
        self.page, self.page_count = page, count
        self.previous.disabled = self.page <= 0
        self.next.disabled = self.page >= self.page_count - 1
        return embed

    async def start(self, interaction: discord.Interaction, *, ephemeral: bool = False) -> None:
        embed = await self._fetch(0)
        if self.page_count <= 1:
            self.stop()
            await interaction.response.send_message(embed=embed, ephemeral=ephemeral)
            return
        self._origin = interaction
        await interaction.response.send_message(embed=embed, view=self, ephemeral=ephemeral)

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.edit_message(embed=await self._fetch(self.page - 1), view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        await interaction.response.edit_message(embed=await self._fetch(self.page + 1), view=self)


# ---------------------------------------------------------------- cog


class Profiles(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.db = bot.db

    @app_commands.command(name="profile", description="See a member's trading profile")
    @app_commands.describe(member="Whose profile to show (you, if left empty)")
    @app_commands.guild_only()
    async def profile(
        self, interaction: discord.Interaction, member: discord.Member | None = None
    ) -> None:
        await self.show_profile(interaction, member or interaction.user)

    @app_commands.command(name="leaderboard", description="The members with the most vouches")
    @app_commands.guild_only()
    async def leaderboard(self, interaction: discord.Interaction) -> None:
        await self.show_leaderboard(interaction)

    async def show_profile(self, interaction: discord.Interaction, member: discord.Member) -> None:
        if not in_guild(interaction):
            await tell(interaction, "You can only use this inside the server.")
            return
        stats = await self.db.profile_stats(interaction.guild_id, member.id)
        comments = await self.db.recent_vouches(interaction.guild_id, member.id, RECENT_COMMENTS)
        await interaction.response.send_message(embed=build_profile_embed(member, stats, comments))

    async def leaderboard_page(self, guild_id: int, page: int) -> tuple[discord.Embed, int]:
        total = await self.db.leaderboard_size(guild_id)
        page_count = max(1, math.ceil(total / LEADERBOARD_PAGE_SIZE))
        embed = discord.Embed(title="🏆 Leaderboard", color=EMBED_COLOR)
        if total == 0:
            embed.description = "No vouches yet. Complete a trade to get on the board!"
            return embed, 1
        offset = page * LEADERBOARD_PAGE_SIZE
        rows = await self.db.leaderboard(guild_id, LEADERBOARD_PAGE_SIZE, offset)
        lines = []
        for position, row in enumerate(rows, start=offset + 1):
            _, badge = rank_for(row["vouches"])
            lines.append(
                f"{MEDALS.get(position, f'**{position}.**')} <@{row['user_id']}> · "
                f"⭐ {row['vouches']} · {row['avg_rating']:.1f}/5 · {badge}"
            )
        embed.description = "\n".join(lines) or "Nothing on this page."
        embed.set_footer(text=f"Page {min(page, page_count - 1) + 1}/{page_count} · {total} members")
        return embed, page_count

    async def show_leaderboard(self, interaction: discord.Interaction) -> None:
        if not in_guild(interaction):
            await tell(interaction, "You can only use this inside the server.")
            return
        guild_id = interaction.guild_id

        async def source(page: int) -> tuple[discord.Embed, int]:
            return await self.leaderboard_page(guild_id, page)

        await PagedView(interaction.user.id, source).start(interaction)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Profiles(bot))
