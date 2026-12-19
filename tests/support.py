"""Fakes for exercising the ticket cog without a Discord connection."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

GUILD_ID = 1
STAFF_ROLE_ID = 50
LOG_CHANNEL_ID = 900

POSTER = 101
ACCEPTER = 102
OUTSIDER = 103
STAFF = 104


async def make_trade_and_ticket(
    db, *, poster: int = POSTER, accepter: int = ACCEPTER, channel_id: int | None = None
) -> tuple[int, int]:
    """A trade that has been accepted: returns (trade_id, ticket_id)."""
    trade_id = await db.create_trade(
        GUILD_ID,
        poster,
        None,
        [("Bread", 1, None)],
        [("Gold", 2, None)],
        max_active=5,
        cooldown_seconds=0,
        lifetime_seconds=3600,
    )
    ticket_id = await db.open_ticket(trade_id, accepter)
    assert ticket_id is not None
    if channel_id is not None:
        await db.set_ticket_channel(ticket_id, channel_id)
        await db.set_ticket_message(ticket_id, 5000 + ticket_id)
    return trade_id, ticket_id


def make_user(
    user_id: int, *, staff: bool = False, admin: bool = False, bot: bool = False,
    manager: bool = False,
) -> MagicMock:
    user = MagicMock(spec=discord.Member)
    user.id = user_id
    user.bot = bot
    user.mention = f"<@{user_id}>"
    user.display_name = f"user{user_id}"
    user.display_avatar = SimpleNamespace(url=f"https://cdn.example/{user_id}.png")
    user.joined_at = datetime(2026, 1, 2, tzinfo=timezone.utc)
    user.guild_permissions = SimpleNamespace(administrator=admin, manage_guild=manager or admin)
    user.roles = [SimpleNamespace(id=STAFF_ROLE_ID)] if staff else []
    user.send = AsyncMock()
    return user


def make_channel(channel_id: int, history_messages=()) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.send = AsyncMock()
    channel.delete = AsyncMock()
    channel.get_partial_message.return_value = MagicMock(edit=AsyncMock())

    async def history(**_kwargs):
        for message in history_messages:
            yield message

    channel.history = history
    return channel


class _Author:
    def __init__(self, user_id: int) -> None:
        self.id = user_id

    def __str__(self) -> str:
        return f"user{self.id}"


def make_history_message(author_id: int, content: str) -> SimpleNamespace:
    return SimpleNamespace(
        created_at=datetime.now(timezone.utc),
        author=_Author(author_id),
        content=content,
        attachments=[],
        embeds=[],
    )


class FakeResponse:
    def __init__(self, interaction: "FakeInteraction") -> None:
        self._interaction = interaction
        self._done = False
        self.modal = None
        self.view = None

    def is_done(self) -> bool:
        return self._done

    async def send_message(self, content=None, *, view=None, embed=None, **kwargs) -> None:
        self._done = True
        self.view = view
        self.ephemeral = kwargs.get("ephemeral", False)
        self._interaction.texts.append(content)
        if embed is not None:
            self._interaction.embeds.append(embed)

    async def defer(self, **_kwargs) -> None:
        self._done = True

    async def send_modal(self, modal) -> None:
        self._done = True
        self.modal = modal

    async def edit_message(self, *, content=None, embed=None, **_kwargs) -> None:
        self._done = True
        self._interaction.texts.append(content)
        if embed is not None:
            self._interaction.embeds.append(embed)


class FakeFollowup:
    def __init__(self, interaction: "FakeInteraction") -> None:
        self._interaction = interaction

    async def send(self, content=None, *, embed=None, **_kwargs) -> None:
        self._interaction.texts.append(content)
        if embed is not None:
            self._interaction.embeds.append(embed)


class FakeInteraction:
    """Just enough of discord.Interaction for the ticket code. texts collects every
    message the user would have seen, in order."""

    def __init__(self, bot: "FakeBot", user: MagicMock, channel_id: int) -> None:
        self.client = bot
        self.user = user
        self.guild_id = GUILD_ID
        self.channel_id = channel_id
        self.texts: list[str | None] = []
        self.embeds: list[discord.Embed] = []
        self.guild = bot.guild
        self.response = FakeResponse(self)
        self.followup = FakeFollowup(self)

    async def edit_original_response(self, *, content=None, **_kwargs) -> None:
        self.texts.append(content)

    @property
    def said(self) -> str:
        return "\n".join(t for t in self.texts if t)


class FakeGuild:
    """Members who are in the server. Anyone else raises NotFound when fetched."""

    def __init__(self) -> None:
        self.members: dict[int, MagicMock] = {}

    def add_member(self, user: MagicMock) -> MagicMock:
        self.members[user.id] = user
        return user

    def get_member(self, user_id: int):
        return self.members.get(user_id)

    async def fetch_member(self, user_id: int):
        if user_id not in self.members:
            raise discord.NotFound(MagicMock(status=404, reason="Not Found"), "unknown member")
        return self.members[user_id]


class FakeBot:
    def __init__(self, db) -> None:
        self.db = db
        self.guild = FakeGuild()
        self.guild_settings = {
            GUILD_ID: SimpleNamespace(
                guild_id=GUILD_ID,
                staff_role_id=STAFF_ROLE_ID,
                log_channel_id=LOG_CHANNEL_ID,
                ticket_category_id=0,
            )
        }
        self.trades = SimpleNamespace(
            trade_embed=AsyncMock(side_effect=lambda *a, **k: discord.Embed()),
            custom_banner=AsyncMock(return_value=None),
            refresh_post=AsyncMock(return_value=True),
            remove_post=AsyncMock(),
        )
        self.cogs: dict[str, object] = {}
        self.channels: dict[int, MagicMock] = {}
        self.log_channel = self.add_channel(LOG_CHANNEL_ID)

    def add_channel(self, channel_id: int, history_messages=()) -> MagicMock:
        channel = make_channel(channel_id, history_messages)
        self.channels[channel_id] = channel
        return channel

    def settings_for(self, guild_id):
        return self.guild_settings.get(guild_id)

    def log_channel_for(self, guild_id):
        settings = self.settings_for(guild_id)
        channel = self.channels.get(settings.log_channel_id) if settings else None
        return channel if isinstance(channel, discord.TextChannel) else None

    def get_cog(self, name: str):
        return self.trades if name == "Trades" else self.cogs.get(name)

    def get_channel(self, channel_id: int):
        return self.channels.get(channel_id)

    def get_guild(self, guild_id: int):
        return self.guild if guild_id == GUILD_ID else None

    async def fetch_channel(self, channel_id: int):
        channel = self.channels.get(channel_id)
        if channel is None:
            raise discord.NotFound(MagicMock(status=404, reason="Not Found"), "gone")
        return channel


def transcripts_sent(log_channel: MagicMock) -> int:
    """How many transcript files were uploaded to the log channel."""
    return sum(1 for call in log_channel.send.await_args_list if "file" in call.kwargs)


# ---------------------------------------------------------------- direct seeding
# Fast ways to put finished trades in the database without playing through the flow.


async def seed_trade(
    db,
    poster: int,
    accepter: int | None = None,
    *,
    trade_status: str = "COMPLETED",
    ticket_status: str | None = "COMPLETED",
) -> tuple[int, int | None]:
    """A trade (and, if accepter is given, a ticket) in exactly the states asked for."""
    async with db.transaction() as conn:
        async with conn.execute(
            "INSERT INTO trades (guild_id, poster_id, status, expires_at, completed_at) "
            "VALUES (?, ?, ?, 9999999999, CASE WHEN ? = 'COMPLETED' THEN unixepoch() END)",
            (GUILD_ID, poster, trade_status, trade_status),
        ) as cursor:
            trade_id = cursor.lastrowid
        ticket_id = None
        if accepter is not None:
            async with conn.execute(
                "INSERT INTO tickets (trade_id, guild_id, poster_id, accepter_id, status) "
                "VALUES (?, ?, ?, ?, ?)",
                (trade_id, GUILD_ID, poster, accepter, ticket_status),
            ) as cursor:
                ticket_id = cursor.lastrowid
    return trade_id, ticket_id


async def seed_vouch(
    db, trade_id: int, ticket_id: int, voucher: int, target: int, rating: int = 5, comment: str = ""
) -> None:
    await db.execute(
        "INSERT INTO vouches (trade_id, ticket_id, guild_id, voucher_id, target_id, rating, comment) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (trade_id, ticket_id, GUILD_ID, voucher, target, rating, comment),
    )


async def seed_completed(
    db, poster: int, accepter: int, *, to_accepter: int | None = 5, to_poster: int | None = None,
    comment: str = "",
) -> tuple[int, int]:
    """A completed trade. to_accepter / to_poster are the ratings each side gave (None = none)."""
    trade_id, ticket_id = await seed_trade(db, poster, accepter)
    if to_accepter is not None:
        await seed_vouch(db, trade_id, ticket_id, poster, accepter, to_accepter, comment)
    if to_poster is not None:
        await seed_vouch(db, trade_id, ticket_id, accepter, poster, to_poster, comment)
    return trade_id, ticket_id


async def post_trade(
    db, poster: int, offer=(("Bread", 1),), request=(("Gold", 1),), *, lifetime: int = 3600,
    channel_id: int = 8000,
) -> int:
    """A normal open listing with a post, like the trade builder makes."""
    trade_id = await db.create_trade(
        GUILD_ID,
        poster,
        None,
        [(n, q, None) for n, q in offer],
        [(n, q, None) for n, q in request],
        max_active=1000,
        cooldown_seconds=0,
        lifetime_seconds=lifetime,
    )
    await db.set_trade_message(trade_id, channel_id, 9000 + trade_id)
    return trade_id
