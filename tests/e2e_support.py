"""A fake Discord that lets the whole bot run end to end without a connection.

What is real: the Bread bot class, all five cogs, the database, discord.py's views,
modals, command checks and DynamicItem routing, and the component payloads (a post's
buttons are serialised with View.to_components(), which is what Discord stores).

What is fake: the gateway, the REST calls, channels, messages and interactions.

Buttons on existing messages are pressed through discord.py's own dispatcher
(ViewStore.dispatch_dynamic_items), using only the custom_id and the stored components.
That is the path a button takes after a restart, so a button the bot forgot to register
shows up here as a failure instead of as a dead button in production.
"""

import asyncio
import itertools
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from discord.components import ActionRow as ActionRowComponent
from discord.utils import MISSING

import bot as bot_module
from config import GuildSettings
from database import Database
from tests.support import GUILD_ID, LOG_CHANNEL_ID, STAFF_ROLE_ID, make_user

TRADE_CHANNEL_ID = 300
PANEL_CHANNEL_ID = 301
TICKET_CATEGORY_ID = 400
BOT_ID = 999

ALL_PERMS = SimpleNamespace(
    view_channel=True,
    send_messages=True,
    embed_links=True,
    attach_files=True,
    read_message_history=True,
    manage_channels=True,
    manage_roles=True,
)


def not_found() -> discord.NotFound:
    return discord.NotFound(MagicMock(status=404, reason="Not Found"), "unknown")


def forbidden() -> discord.Forbidden:
    return discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "missing access")


# ---------------------------------------------------------------- messages and channels


def check_attachment_refs(embeds, attached, *, sending: bool = False) -> None:
    """An embed image of attachment://name only shows if that file is on the message.
    And when sending, every file must be shown by some embed: Discord displays a file that
    no embed uses as a loose picture above the message."""
    if sending:
        shown = {
            part.url[len("attachment://"):]
            for embed in embeds if embed is not None
            for part in (embed.image, embed.thumbnail)
            if part and part.url and part.url.startswith("attachment://")
        }
        stray = set(attached) - shown
        if stray:
            raise AssertionError(f"attached but not shown in any embed (would float above it): {sorted(stray)}")
    for embed in embeds:
        if embed is None:
            continue
        for part in (embed.image, embed.thumbnail):
            url = part.url if part else None
            if url and url.startswith("attachment://") and url[len("attachment://"):] not in attached:
                raise AssertionError(f"embed shows {url} but the message has only {sorted(attached)}")


class FakeMessage:
    def __init__(self, world, channel, content, embed, view, file, allowed_mentions,
                 files=()) -> None:
        self.id = next(world.ids)
        self.channel = channel
        self.files = [f.filename for f in files]
        self.content = content or ""
        self.embeds = [embed] if embed is not None else []
        self.attachments: list = [SimpleNamespace(filename=name, url=f"https://cdn.test/{name}") for name in self.files]
        self.file = file
        self.allowed_mentions = allowed_mentions
        self.author = world.guild.me
        self.created_at = datetime.now(timezone.utc)
        self.flags = discord.MessageFlags()
        self.set_view(view)

    def set_view(self, view) -> None:
        self.payload = view.to_components() if view is not None else []
        self.components = [ActionRowComponent(row) for row in self.payload]

    @property
    def embed(self) -> discord.Embed | None:
        return self.embeds[0] if self.embeds else None

    @property
    def jump_url(self) -> str:
        return f"https://discord.com/channels/{GUILD_ID}/{self.channel.id}/{self.id}"

    @property
    def custom_ids(self) -> list[str]:
        return [c["custom_id"] for row in self.payload for c in row["components"]]

    def custom_id(self, label: str) -> str:
        for row in self.payload:
            for component in row["components"]:
                if component.get("label") == label:
                    return component["custom_id"]
        raise AssertionError(f"no button labelled {label!r}; has {self.labels}")

    @property
    def labels(self) -> list[str]:
        return [c.get("label") for row in self.payload for c in row["components"]]

    def field(self, name: str) -> str:
        for field in self.embed.fields:
            if field.name == name:
                return field.value
        raise AssertionError(f"no embed field {name!r}")


class FakePartialMessage:
    def __init__(self, channel, message_id: int) -> None:
        self.channel = channel
        self.id = message_id

    def _find(self) -> FakeMessage:
        for message in self.channel.messages:
            if message.id == self.id:
                return message
        raise not_found()

    async def edit(self, *, embed=MISSING, view=MISSING, content=MISSING, **_kwargs) -> None:
        message = self._find()
        if embed is not MISSING:
            check_attachment_refs([embed], message.files)
            message.embeds = [embed] if embed is not None else []
        if view is not MISSING:
            message.set_view(view)
            if view is not None and not view.is_finished():
                self.channel.world.bot._connection.store_view(view, self.id)  # as PartialMessage.edit
        if content is not MISSING:
            message.content = content or ""

    async def delete(self) -> None:
        self.channel.messages.remove(self._find())


def make_text_channel(world, channel_id: int, name: str) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.name = name
    channel.mention = f"<#{channel_id}>"
    channel.messages = []
    channel.deleted = False
    channel.permissions_for = lambda _member: ALL_PERMS
    channel.guild = world.guild
    channel.world = world

    async def send(content=None, *, embed=None, view=None, file=None, files=(),
                   allowed_mentions=None, **_kw):
        if channel.deleted:
            raise not_found()
        world.events.append(f"send:{name}")
        await asyncio.sleep(0)
        check_attachment_refs([embed], {f.filename for f in files}, sending=bool(files))
        message = FakeMessage(world, channel, content, embed, view, file, allowed_mentions, files)
        channel.messages.append(message)
        world.sent.append(message)
        if view is not None and not view.is_finished():
            world.bot._connection.store_view(view, message.id)  # what Messageable.send does
        return message

    async def history(limit=None, oldest_first=False):
        for message in list(channel.messages):
            yield message

    async def delete(*, reason=None):
        channel.deleted = True
        world.channels.pop(channel_id, None)

    channel.send = AsyncMock(side_effect=send)
    channel.history = history
    channel.delete = AsyncMock(side_effect=delete)
    channel.get_partial_message = lambda message_id: FakePartialMessage(channel, message_id)
    return channel


class FakeGuild:
    id = GUILD_ID

    def __init__(self, world) -> None:
        self.world = world
        self.members: dict[int, MagicMock] = {}
        self.default_role = MagicMock(spec=discord.Role)
        self.staff_role = MagicMock(spec=discord.Role)
        self.staff_role.id = STAFF_ROLE_ID
        self.me = make_user(BOT_ID, bot=True)
        self.me.guild_permissions = SimpleNamespace(
            administrator=False, manage_guild=False, manage_channels=True, manage_roles=True,
            view_channel=True, send_messages=True, embed_links=True, attach_files=True,
            read_message_history=True,
        )
        self.default_role.is_default = lambda: True
        self.roles: dict[int, MagicMock] = {STAFF_ROLE_ID: self.staff_role}
        self.made: list[SimpleNamespace] = []  # roles, categories and channels Bread created
        self.created: list[SimpleNamespace] = []
        self.fail_channel_creation: Exception | None = None
        self.channel_creation_delay = 0.0

    def add_member(self, user: MagicMock) -> MagicMock:
        self.members[user.id] = user
        return user

    def get_member(self, user_id: int):
        return self.members.get(user_id)

    async def fetch_member(self, user_id: int):
        if user_id not in self.members:
            raise not_found()
        return self.members[user_id]

    def get_role(self, role_id: int):
        return self.roles.get(role_id)

    async def create_role(self, *, name, colour=None, mentionable=False, reason=None):
        role = MagicMock(spec=discord.Role)
        role.id = next(self.world.ids)
        role.name = name
        role.mention = f"<@&{role.id}>"
        role.mentionable = mentionable
        role.managed = False
        role.is_default = lambda: False
        self.roles[role.id] = role
        self.made.append(SimpleNamespace(kind="role", obj=role))
        return role

    async def create_category(self, name, *, overwrites=None, reason=None):
        category = MagicMock(spec=discord.CategoryChannel)
        category.id = next(self.world.ids)
        category.name = name
        category.mention = f"<#{category.id}>"
        category.permissions_for = lambda _member: ALL_PERMS
        self.world.channels[category.id] = category
        self.made.append(SimpleNamespace(kind="category", obj=category, overwrites=overwrites))
        return category

    def get_channel(self, channel_id: int):
        return self.world.channels.get(channel_id)

    async def create_text_channel(self, name, *, category=None, overwrites=None, topic=None, reason=None):
        self.world.events.append("create_channel")
        await asyncio.sleep(self.channel_creation_delay)
        if self.fail_channel_creation is not None:
            error, self.fail_channel_creation = self.fail_channel_creation, None
            raise error
        channel = make_text_channel(self.world, next(self.world.ids), name)
        self.world.channels[channel.id] = channel
        self.created.append(
            SimpleNamespace(channel=channel, category=category, overwrites=overwrites, topic=topic)
        )
        self.made.append(
            SimpleNamespace(kind="channel", obj=channel, category=category, overwrites=overwrites)
        )
        return channel


# ---------------------------------------------------------------- interactions


class E2EResponse:
    """discord.InteractionResponse, including its rule that you can answer only once."""

    def __init__(self, interaction: "E2EInteraction") -> None:
        self._interaction = interaction
        self._done = False
        self.modal = None
        self.view = None
        self.embed = None
        self.deferred = False

    def is_done(self) -> bool:
        return self._done

    def _answer(self, kind: str, **seen) -> None:
        if self._done:
            raise discord.InteractionResponded(self._interaction)
        self._done = True
        self._interaction.world.events.append(kind)
        self._interaction.responses.append(SimpleNamespace(kind=kind, **seen))

    async def send_message(
        self, content=None, *, embed=None, view=None, ephemeral=False, allowed_mentions=None, **_kw
    ) -> None:
        self._answer(
            "respond", content=content, embed=embed, view=view, ephemeral=ephemeral,
            allowed_mentions=allowed_mentions,
        )
        self.view, self.embed = view, embed

    async def defer(self, *, ephemeral=False, thinking=False) -> None:
        self._answer("defer", content=None, embed=None, view=None, ephemeral=ephemeral,
                     allowed_mentions=None)
        self.deferred = True

    async def send_modal(self, modal) -> None:
        self._answer("modal", content=None, embed=None, view=None, ephemeral=True,
                     allowed_mentions=None)
        self.modal = modal

    async def edit_message(self, *, content=MISSING, embed=MISSING, view=MISSING, **_kw) -> None:
        self._answer(
            "edit", content=None if content is MISSING else content,
            embed=None if embed is MISSING else embed,
            view=None if view is MISSING else view, ephemeral=True, allowed_mentions=None,
        )
        if view is not MISSING:
            self.view = view
        if embed is not MISSING:
            self.embed = embed


class E2EFollowup:
    def __init__(self, interaction: "E2EInteraction") -> None:
        self._interaction = interaction

    async def send(self, content=None, *, embed=None, view=None, ephemeral=False,
                   allowed_mentions=None, **_kw) -> None:
        if not self._interaction.response.is_done():
            raise RuntimeError("followup.send before the interaction was answered")
        self._interaction.responses.append(
            SimpleNamespace(kind="followup", content=content, embed=embed, view=view,
                            ephemeral=ephemeral, allowed_mentions=allowed_mentions)
        )


class E2EInteraction:
    def __init__(self, world, user, channel_id, message, custom_id, guild_id, namespace) -> None:
        self.world = world
        self.client = world.bot
        self.user = user
        self.guild_id = guild_id
        self.guild = world.guild if guild_id else None
        self.channel_id = channel_id
        self.message = message
        self.created_at = datetime.now(timezone.utc)
        self.data = {"custom_id": custom_id, "component_type": 2} if custom_id else {}
        self.namespace = namespace or SimpleNamespace()
        self.responses: list[SimpleNamespace] = []
        self.response = E2EResponse(self)
        self.followup = E2EFollowup(self)

    async def edit_original_response(self, *, content=MISSING, embed=MISSING, view=MISSING, **_kw):
        if not self.response.is_done():
            raise RuntimeError("edit_original_response before the interaction was answered")
        self.responses.append(
            SimpleNamespace(
                kind="edit_original", content=None if content is MISSING else content,
                embed=None if embed is MISSING else embed,
                view=None if view is MISSING else view, ephemeral=True, allowed_mentions=None,
            )
        )

    @property
    def said(self) -> str:
        """Everything the user was told, as text."""
        return "\n".join(r.content for r in self.responses if r.content)

    @property
    def embeds(self) -> list[discord.Embed]:
        return [r.embed for r in self.responses if r.embed is not None]


# ---------------------------------------------------------------- the world


class _ErrorLog(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class World:
    """One server, one database file, and a bot that can be restarted over them."""

    def __init__(self, directory: Path) -> None:
        self.path = directory / "bot.db"
        self.ids = itertools.count(10_000)
        self.events: list[str] = []
        self.sent: list[FakeMessage] = []
        self.channels: dict[int, MagicMock] = {}
        self.guild = FakeGuild(self)
        self.bot = None
        self.errors = _ErrorLog()
        self.configured = True
        self.panel_channel = self.add_channel(PANEL_CHANNEL_ID, "trade-panel")
        self.trade_channel = self.add_channel(TRADE_CHANNEL_ID, "trades")
        self.log_channel = self.add_channel(LOG_CHANNEL_ID, "bread-log")
        self.category = MagicMock(spec=discord.CategoryChannel)
        self.category.id = TICKET_CATEGORY_ID
        self.category.permissions_for = lambda _member: ALL_PERMS
        self.channels[TICKET_CATEGORY_ID] = self.category

    def add_channel(self, channel_id: int, name: str) -> MagicMock:
        channel = make_text_channel(self, channel_id, name)
        self.channels[channel_id] = channel
        return channel

    def add_member(self, user_id: int, **kwargs) -> MagicMock:
        member = make_user(user_id, **kwargs)
        member.guild = self.guild
        return self.guild.add_member(member)

    async def start(self) -> None:
        for name in ("discord", "bread"):
            logging.getLogger(name).addHandler(self.errors)
        bot = bot_module.Bread(SimpleNamespace(discord_token="test-token"))
        # What login() does before anything else: binds the bot to the running loop, which
        # event dispatch needs. (A private hook, but discord.py is pinned.)
        await bot._async_setup_hook()
        bot.db = Database(self.path)
        await bot.db.connect()
        await bot.load_settings()
        if self.configured and GUILD_ID not in bot.guild_settings:
            await bot.save_settings(GuildSettings(
                guild_id=GUILD_ID, trade_category_id=200, panel_channel_id=PANEL_CHANNEL_ID,
                trade_channel_id=TRADE_CHANNEL_ID, ticket_category_id=TICKET_CATEGORY_ID,
                staff_role_id=STAFF_ROLE_ID, log_channel_id=LOG_CHANNEL_ID,
            ))
        bot.get_guild = lambda guild_id: self.guild if guild_id == GUILD_ID else None
        bot.get_channel = self.channels.get

        async def fetch_channel(channel_id: int):
            if channel_id not in self.channels:
                raise not_found()
            return self.channels[channel_id]

        bot.fetch_channel = fetch_channel
        for cog in bot_module.COGS:
            await bot.load_extension(cog)
        # The sweep waits for a gateway connection that never comes; tests call it by hand.
        bot.get_cog("Extras").expiry_loop.cancel()
        self.bot = bot

    async def stop(self) -> None:
        if self.bot is not None:
            await self.bot.close()
            self.bot = None
        for name in ("discord", "bread"):
            logging.getLogger(name).removeHandler(self.errors)

    async def restart(self) -> None:
        """Stop the bot and start a new one over the same database and the same server."""
        await self.stop()
        await self.start()

    @property
    def db(self) -> Database:
        return self.bot.db

    def cog(self, name: str):
        return self.bot.get_cog(name)

    def interaction(self, user, *, channel_id=TRADE_CHANNEL_ID, message=None, custom_id=None,
                    guild_id=GUILD_ID, namespace=None) -> E2EInteraction:
        return E2EInteraction(self, user, channel_id, message, custom_id, guild_id, namespace)

    async def settle(self) -> None:
        """Wait for button handlers and event listeners that discord.py started as tasks."""
        for _ in range(100):
            pending = [
                t for t in asyncio.all_tasks()
                if not t.done()
                and t.get_name().startswith(("discord-ui-dynamic-item", "discord.py:"))
            ]
            if not pending:
                return
            await asyncio.gather(*pending, return_exceptions=True)
        raise AssertionError("tasks kept spawning tasks")

    # -- pressing things

    async def press(self, message: FakeMessage, button: str, user, *, channel_id=None,
                    guild_id=GUILD_ID) -> E2EInteraction:
        """Press a button that already sits on a message, as after a restart.

        button is a label or a custom_id. Goes through discord.py's real dispatcher and
        fails if the bot has no handler registered for that custom_id.
        """
        i = (self.press_nowait(message, button, user, channel_id=channel_id, guild_id=guild_id))
        await self.settle()
        return i

    def press_nowait(self, message, button, user, *, channel_id=None, guild_id=GUILD_ID):
        custom_id = button if button in message.custom_ids else message.custom_id(button)
        store = self.bot._connection._view_store
        if not any(p.fullmatch(custom_id) for p in store._dynamic_items):
            raise AssertionError(f"{custom_id!r} has no registered handler: the button is dead")
        i = self.interaction(
            user, channel_id=channel_id or message.channel.id, message=message,
            custom_id=custom_id, guild_id=guild_id,
        )
        store.dispatch_dynamic_items(2, custom_id, i)
        return i

    async def click(self, view, user, label: str, *, channel_id=TRADE_CHANNEL_ID,
                    guild_id=GUILD_ID) -> E2EInteraction:
        """Click a button in an ephemeral view (the builder, a confirmation, a pager)."""
        i = self.interaction(user, channel_id=channel_id, guild_id=guild_id)
        item = self._find(view, label=label)
        assert not item.disabled, f"{label!r} is disabled"
        await self._run(view, item, i)
        return i

    async def choose(self, view, user, placeholder: str, value, *, channel_id=TRADE_CHANNEL_ID):
        i = self.interaction(user, channel_id=channel_id)
        item = self._find(view, placeholder=placeholder)
        item._values = [str(value)]
        await self._run(view, item, i)
        return i

    async def submit(self, modal, user, *, channel_id=TRADE_CHANNEL_ID, **fields) -> E2EInteraction:
        """Fill in and submit a modal. Fields are keyed by the input's label, with
        underscores standing for spaces."""
        by_label = {c.label.replace(" ", "_"): c for c in modal.children}
        for name, value in fields.items():
            by_label[name]._value = value
        i = self.interaction(user, channel_id=channel_id)
        try:
            await modal.on_submit(i)
        except Exception as error:  # discord.py hands these to Modal.on_error
            await modal.on_error(i, error)
        return i

    @staticmethod
    def _find(view, *, label=None, placeholder=None):
        for child in view.children:
            if label is not None and getattr(child, "label", None) == label:
                return child
            if placeholder is not None and getattr(child, "placeholder", None) == placeholder:
                return child
        have = [getattr(c, "label", None) or getattr(c, "placeholder", None) for c in view.children]
        raise AssertionError(f"no component {label or placeholder!r}; the view has {have}")

    @staticmethod
    async def _run(view, item, interaction) -> None:
        # What discord.ui.View._scheduled_task does, minus the gateway.
        try:
            if await view.interaction_check(interaction):
                await item.callback(interaction)
        except Exception as error:
            await view.on_error(interaction, error, item)

    async def invoke(self, command, actor, *, channel_id=TRADE_CHANNEL_ID, guild_id=GUILD_ID,
                     namespace=None, **kwargs) -> E2EInteraction:
        """Run a slash command the way the command tree does: checks first, then the
        callback, with errors going to the tree's error handler."""
        i = self.interaction(actor, channel_id=channel_id, guild_id=guild_id, namespace=namespace)
        try:
            if not await command._check_can_run(i):
                raise discord.app_commands.CheckFailure("failed")
            await command.callback(command.binding, i, **kwargs)
        except discord.app_commands.AppCommandError as error:
            await self.bot.tree.on_error(i, error)
        except Exception as error:
            await self.bot.tree.on_error(i, discord.app_commands.CommandInvokeError(command, error))
        return i


# ---------------------------------------------------------------- mention safety

_RAW_EVERYONE = re.compile(r"@(everyone|here)")
_RAW_MENTION_ID = re.compile(r"@[!&]?\d{17,20}")


def embed_text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or "", embed.footer.text or ""]
    parts += [embed.author.name or ""]
    for field in embed.fields:
        parts += [field.name or "", field.value or ""]
    return "\n".join(parts)


def mention_problems(world: World, dms: list[tuple[str, MagicMock]] = ()) -> list[str]:
    """Everything the bot sent that could ping someone it shouldn't.

    A raw @everyone/@here, or a raw user/role mention built from typed text, must have
    been escaped. A message with text must carry its own allowed_mentions, and those may
    only name the traders (users) or the staff role.
    """
    problems = []
    texts = []
    for message in world.sent:
        text = "\n".join([message.content] + [embed_text(e) for e in message.embeds])
        texts.append((f"message {message.id} in #{message.channel.name}", text))
        mentions = message.allowed_mentions
        if message.content and mentions is None:
            problems.append(f"message {message.id} has text but no allowed_mentions")
        if mentions is not None:
            if mentions.everyone is True:
                problems.append(f"message {message.id} allows @everyone")
            if isinstance(mentions.roles, list) and [r.id for r in mentions.roles] != [STAFF_ROLE_ID]:
                problems.append(f"message {message.id} allows roles other than staff")
    for name, text in dms:
        texts.append((name, text))
    for where, text in texts:
        if _RAW_EVERYONE.search(text):
            problems.append(f"{where} contains a raw @everyone/@here")
        if _RAW_MENTION_ID.search(text):
            problems.append(f"{where} contains a raw typed mention")
    return problems
