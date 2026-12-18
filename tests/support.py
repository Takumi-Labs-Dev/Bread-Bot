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


def make_user(user_id: int, *, staff: bool = False) -> MagicMock:
    user = MagicMock(spec=discord.Member)
    user.id = user_id
    user.mention = f"<@{user_id}>"
    user.guild_permissions = SimpleNamespace(administrator=False)
    user.roles = [SimpleNamespace(id=STAFF_ROLE_ID)] if staff else []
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

    async def send_message(self, content=None, *, view=None, **_kwargs) -> None:
        self._done = True
        self.view = view
        self._interaction.texts.append(content)

    async def defer(self, **_kwargs) -> None:
        self._done = True

    async def send_modal(self, modal) -> None:
        self._done = True
        self.modal = modal

    async def edit_message(self, *, content=None, **_kwargs) -> None:
        self._done = True
        self._interaction.texts.append(content)


class FakeFollowup:
    def __init__(self, interaction: "FakeInteraction") -> None:
        self._interaction = interaction

    async def send(self, content=None, **_kwargs) -> None:
        self._interaction.texts.append(content)


class FakeInteraction:
    """Just enough of discord.Interaction for the ticket code. texts collects every
    message the user would have seen, in order."""

    def __init__(self, bot: "FakeBot", user: MagicMock, channel_id: int) -> None:
        self.client = bot
        self.user = user
        self.guild_id = GUILD_ID
        self.channel_id = channel_id
        self.texts: list[str | None] = []
        self.response = FakeResponse(self)
        self.followup = FakeFollowup(self)

    async def edit_original_response(self, *, content=None, **_kwargs) -> None:
        self.texts.append(content)

    @property
    def said(self) -> str:
        return "\n".join(t for t in self.texts if t)


class FakeBot:
    def __init__(self, db) -> None:
        self.db = db
        self.config = SimpleNamespace(
            guild_id=GUILD_ID,
            staff_role_id=STAFF_ROLE_ID,
            log_channel_id=LOG_CHANNEL_ID,
            ticket_category_id=0,
        )
        self.trades = SimpleNamespace(
            trade_embed=AsyncMock(side_effect=lambda *a, **k: discord.Embed()),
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

    def get_cog(self, name: str):
        return self.trades if name == "Trades" else self.cogs.get(name)

    def get_channel(self, channel_id: int):
        return self.channels.get(channel_id)

    async def fetch_channel(self, channel_id: int):
        channel = self.channels.get(channel_id)
        if channel is None:
            raise discord.NotFound(MagicMock(status=404, reason="Not Found"), "gone")
        return channel


def transcripts_sent(log_channel: MagicMock) -> int:
    """How many transcript files were uploaded to the log channel."""
    return sum(1 for call in log_channel.send.await_args_list if "file" in call.kwargs)
