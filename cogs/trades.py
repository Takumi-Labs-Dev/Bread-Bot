"""Trade creation flow and trade posts.

Contract for other cogs:
- Trades.refresh_post(trade_id) re-renders a trade's post from the database.
- Trades.trade_embed(trade, items) builds the post embed.
- The Accept button calls Tickets.start_ticket(interaction, trade) (Stage 4) after
  checking the poster, ban and status. The bot dispatches "trade_posted" with the
  trade ID after a post goes live.
"""

import functools
import logging
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

import discord
from discord.ext import commands

import branding
from cogs.admin import BANNER_SETTING, CREATE_TRADE_CUSTOM_ID, EMBED_COLOR, NOT_SET_UP
from database import PostRefused

log = logging.getLogger("bread.trades")

MAX_ITEMS = 10
MAX_ACTIVE_LISTINGS = 5
POST_COOLDOWN_SECONDS = 120
LISTING_LIFETIME_SECONDS = 7 * 24 * 3600
MAX_NOTE = 300
MAX_NAME = 100
MAX_QUANTITY = 1_000_000
BUILDER_TIMEOUT = 840  # Discord stops accepting edits to the message after 15 minutes.
SELECT_PAGE_SIZE = 24  # Leaves room for the "More" option in a 25-option dropdown.
FIELD_LIMIT = 1024

ACCEPT_PREFIX = "bread:trade:accept:"
DELETE_PREFIX = "bread:trade:delete:"

STATUS_LABELS = {
    "OPEN": "🟢 Open",
    "IN_TICKET": "🟡 In a ticket",
    "COMPLETED": "✅ Completed",
    "DELETED": "🗑️ Deleted",
    "EXPIRED": "⌛ Expired",
}
STATUS_BLURBS = {
    "OPEN": "Press **Accept** to start a private trade ticket.",
    "IN_TICKET": "Someone accepted this trade. It's in a private ticket now.",
    "COMPLETED": "This trade was completed. 🎉",
    "DELETED": "The poster removed this listing.",
    "EXPIRED": "This listing ran out of time.",
}
STATUS_COLORS = {
    "OPEN": EMBED_COLOR,
    "IN_TICKET": discord.Color.gold(),
    "COMPLETED": discord.Color.green(),
    "DELETED": discord.Color.dark_grey(),
    "EXPIRED": discord.Color.dark_grey(),
}

_QUANTITY = re.compile(r"[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+")


# ---------------------------------------------------------------- helpers


def parse_quantity(raw: str) -> int:
    """A whole number from 1 to 1,000,000. Raises ValueError with a user-facing message."""
    text = raw.strip()
    if not _QUANTITY.fullmatch(text):
        raise ValueError("Quantity must be a whole number, like 5 or 1,000.")
    quantity = int(text.replace(",", ""))
    if not 1 <= quantity <= MAX_QUANTITY:
        raise ValueError("Quantity must be between 1 and 1,000,000.")
    return quantity


def clean_item_name(raw: str) -> str:
    name = " ".join(raw.split())
    if not name:
        raise ValueError("The item name can't be empty.")
    if len(name) > MAX_NAME:
        raise ValueError(f"Item names can be at most {MAX_NAME} characters.")
    return name


def clean_note(raw: str) -> str | None:
    note = raw.strip()
    if len(note) > MAX_NOTE:
        raise ValueError(f"Notes can be at most {MAX_NOTE} characters.")
    return note or None


def safe(text: str) -> str:
    """Make user-typed text display literally: no pings, no stray formatting."""
    return discord.utils.escape_markdown(discord.utils.escape_mentions(text))


def format_wait(seconds: int) -> str:
    minutes, secs = divmod(max(1, seconds), 60)
    return f"{minutes}m {secs}s" if minutes else f"{secs}s"


def refusal_message(exc: PostRefused) -> str:
    if exc.reason == "banned":
        return "You're banned from trading here. Contact staff if you think this is a mistake."
    if exc.reason == "limit":
        return (
            f"You've reached the limit of {MAX_ACTIVE_LISTINGS} active listings. "
            "Delete one or wait for one to finish."
        )
    return f"Please wait {format_wait(exc.retry_after)} before posting another trade."


def format_items(items: Sequence[Mapping]) -> str:
    """Item lines that always fit in one embed field."""
    if not items:
        return "—"
    budget = (FIELD_LIMIT - (len(items) - 1)) // len(items)
    lines = []
    for item in items:
        prefix = f"▸ **{item['quantity']:,}×** "
        name = safe(item["name"])
        room = budget - len(prefix)
        if len(name) > room:
            name = name[: room - 1].rstrip() + "…"
        lines.append(prefix + name)
    return "\n".join(lines)


def quote(text: str) -> str:
    """Show text as a quote block inside an embed field."""
    return "\n".join(f"> {line}" if line else ">" for line in text.splitlines())


def build_trade_embed(
    trade: Mapping,
    items: Sequence[Mapping],
    *,
    poster: discord.abc.User | None,
    vouches: int,
    banner: str | None,
) -> discord.Embed:
    """A trade post. banner is an image URL (the server's own, or attachment://...).

    The fields form a 3 x 2 grid so every column lines up:
        Offering | Wants in return | Trader
        Reputation | Expires | Listed
    and the note, when there is one, spans the full width underneath."""
    status = trade["status"]
    e = branding.emoji
    embed = discord.Embed(
        title=f"Trade #{trade['id']}" if trade["id"] else "Trade preview",
        description=f"**{STATUS_LABELS.get(status, status)}** · {STATUS_BLURBS.get(status, '')}",
        color=STATUS_COLORS.get(status, EMBED_COLOR),
        timestamp=datetime.fromtimestamp(trade["created_at"], tz=timezone.utc),
    )
    if poster is not None:
        embed.set_author(name=f"{poster.display_name} is trading", icon_url=poster.display_avatar.url)
    offer = sorted((i for i in items if i["side"] == "OFFER"), key=lambda i: i["position"])
    request = sorted((i for i in items if i["side"] == "REQUEST"), key=lambda i: i["position"])
    embed.add_field(name=f"{e('gift')} Offering", value=format_items(offer), inline=True)
    embed.add_field(name=f"{e('search')} Wants in return", value=format_items(request), inline=True)
    embed.add_field(name=f"{e('loaf')} Trader", value=f"<@{trade['poster_id']}>", inline=True)
    embed.add_field(
        name=f"{e('star')} Reputation",
        value=f"{vouches} vouch{'' if vouches == 1 else 'es'}",
        inline=True,
    )
    embed.add_field(name=f"{e('hourglass')} Expires", value=f"<t:{trade['expires_at']}:R>", inline=True)
    embed.add_field(name=f"{e('calendar')} Listed", value=f"<t:{trade['created_at']}:d>", inline=True)
    if trade["note"]:
        embed.add_field(
            name=f"{e('scroll')} Note",
            value=quote(discord.utils.escape_mentions(trade["note"])),
            inline=False,
        )
    if banner:
        embed.set_image(url=banner)
    embed.set_footer(text=f"{branding.FOOTER} · Trade #{trade['id']}" if trade["id"] else branding.FOOTER)
    return embed


async def tell(interaction: discord.Interaction, message: str) -> None:
    """Send an ephemeral message, whether or not the interaction was answered yet."""
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        log.warning("Could not deliver message to user", exc_info=True)


async def report_error(interaction: discord.Interaction, error: Exception) -> None:
    log.error("Error handling interaction", exc_info=error)
    await tell(interaction, "Something went wrong. Please try again in a moment.")


def friendly_errors(callback):
    """Make a persistent button's callback report its own failures.

    discord.py never calls DynamicItem.on_error: its dispatcher only logs an exception
    from a callback, so without this the user would see a bare "interaction failed".
    """

    @functools.wraps(callback)
    async def wrapper(self, interaction: discord.Interaction) -> None:
        try:
            await callback(self, interaction)
        except Exception as error:
            await self.on_error(interaction, error)

    return wrapper


def in_guild(interaction: discord.Interaction) -> bool:
    return interaction.guild_id is not None and isinstance(interaction.user, discord.Member)


# ---------------------------------------------------------------- persistent buttons


class CreateTradeButton(
    discord.ui.DynamicItem[discord.ui.Button], template=re.escape(CREATE_TRADE_CUSTOM_ID)
):
    def __init__(self) -> None:
        super().__init__(
            discord.ui.Button(
                label="Create Trade",
                style=discord.ButtonStyle.success,
                custom_id=CREATE_TRADE_CUSTOM_ID,
            )
        )

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match, /
    ) -> "CreateTradeButton":
        return cls()

    @friendly_errors
    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.client.get_cog("Trades").start_builder(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await report_error(interaction, error)


class AcceptButton(
    discord.ui.DynamicItem[discord.ui.Button], template=ACCEPT_PREFIX + r"(?P<id>[0-9]+)"
):
    def __init__(self, trade_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Accept",
                emoji="✅",
                style=discord.ButtonStyle.success,
                custom_id=f"{ACCEPT_PREFIX}{trade_id}",
            )
        )
        self.trade_id = trade_id

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match, /
    ) -> "AcceptButton":
        return cls(int(match["id"]))

    @friendly_errors
    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.client.get_cog("Trades").accept(interaction, self.trade_id)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await report_error(interaction, error)


class DeleteButton(
    discord.ui.DynamicItem[discord.ui.Button], template=DELETE_PREFIX + r"(?P<id>[0-9]+)"
):
    def __init__(self, trade_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Delete",
                emoji="🗑️",
                style=discord.ButtonStyle.danger,
                custom_id=f"{DELETE_PREFIX}{trade_id}",
            )
        )
        self.trade_id = trade_id

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match, /
    ) -> "DeleteButton":
        return cls(int(match["id"]))

    @friendly_errors
    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.client.get_cog("Trades").begin_delete(interaction, self.trade_id)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await report_error(interaction, error)


class ConfirmDelete(discord.ui.View):
    def __init__(self, cog: "Trades", trade_id: int, owner_id: int) -> None:
        super().__init__(timeout=60)
        self.cog = cog
        self.trade_id = trade_id
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id and in_guild(interaction):
            return True
        await tell(interaction, "Only the poster can delete this trade.")
        return False

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await report_error(interaction, error)

    @discord.ui.button(label="Yes, delete it", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.stop()
        # The status check and the poster check happen inside one UPDATE.
        deleted = await self.cog.db.transition_trade(
            self.trade_id, "OPEN", "DELETED", poster_id=interaction.user.id
        )
        if not deleted:
            await interaction.response.edit_message(
                content="This trade can't be deleted any more. Someone may have just accepted it.",
                view=None,
            )
            return
        await interaction.response.edit_message(
            content=f"Trade #{self.trade_id} was deleted.", view=None
        )
        await self.cog.remove_post(self.trade_id)

    @discord.ui.button(label="Keep it", style=discord.ButtonStyle.secondary)
    async def keep(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content="Your trade is still up.", view=None)


# ---------------------------------------------------------------- builder


@dataclass
class Item:
    name: str
    quantity: int
    catalog_id: int | None = None


class QuantityModal(discord.ui.Modal):
    def __init__(self, builder: "TradeBuilder", name: str, catalog_id: int) -> None:
        super().__init__(title=f"How many {name}?"[:45])
        self.builder = builder
        self.item_name = name
        self.catalog_id = catalog_id
        self.quantity = discord.ui.TextInput(
            label="Quantity", placeholder="1 to 1,000,000", default="1", max_length=11
        )
        self.add_item(self.quantity)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.builder.submit_item(
            interaction, self.item_name, self.quantity.value, self.catalog_id
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await report_error(interaction, error)


class ManualModal(discord.ui.Modal):
    def __init__(self, builder: "TradeBuilder") -> None:
        super().__init__(title="Type an item")
        self.builder = builder
        self.name = discord.ui.TextInput(label="Item name", max_length=MAX_NAME)
        self.quantity = discord.ui.TextInput(
            label="Quantity", placeholder="1 to 1,000,000", default="1", max_length=11
        )
        self.add_item(self.name)
        self.add_item(self.quantity)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.builder.submit_item(interaction, self.name.value, self.quantity.value, None)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await report_error(interaction, error)


class NoteModal(discord.ui.Modal):
    def __init__(self, builder: "TradeBuilder") -> None:
        super().__init__(title="Add a note")
        self.builder = builder
        self.note = discord.ui.TextInput(
            label="Note (optional)",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=MAX_NOTE,
            default=builder.note,
        )
        self.add_item(self.note)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            self.builder.note = clean_note(self.note.value)
        except ValueError as exc:
            await tell(interaction, str(exc))
            return
        self.builder.mode = "preview"
        await self.builder.show(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await report_error(interaction, error)


class TradeBuilder(discord.ui.View):
    """The ephemeral, step-by-step trade builder. One per user at a time.

    Modes: pick (dropdowns), list (items on the current side), remove, note, preview.
    The view is rebuilt from scratch on every render.
    """

    def __init__(self, cog: "Trades", interaction: discord.Interaction) -> None:
        super().__init__(timeout=BUILDER_TIMEOUT)
        self.cog = cog
        self.db = cog.db
        self.origin = interaction
        self.user = interaction.user
        self.guild_id = interaction.guild_id
        self.items: dict[str, list[Item]] = {"OFFER": [], "REQUEST": []}
        self.note: str | None = None
        self.side = "OFFER"
        self.mode = "pick"
        self.cat_id: int | None = None
        self.sub_id: int | None = None
        self.pages = {"cat": 0, "sub": 0, "item": 0}
        self.posting = False

    # -- view plumbing

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.user.id and in_guild(interaction):
            return True
        await tell(interaction, "This isn't your trade builder.")
        return False

    async def on_timeout(self) -> None:
        self.cog.release(self)
        try:
            await self.origin.edit_original_response(
                content="This trade builder expired. Press **Create Trade** to start again.",
                embed=None,
                view=None,
            )
        except discord.HTTPException:
            pass

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await report_error(interaction, error)

    def finish(self) -> None:
        self.stop()
        self.cog.release(self)

    async def show(self, interaction: discord.Interaction) -> None:
        embed = await self.render()
        await interaction.response.edit_message(content=None, embed=embed, view=self)

    # -- data

    def add_item_to_side(self, item: Item) -> str | None:
        """Add (or merge into) an item on the current side. Returns an error message or None."""
        side = self.items[self.side]
        for existing in side:
            if existing.name.casefold() == item.name.casefold():
                total = existing.quantity + item.quantity
                if total > MAX_QUANTITY:
                    return f"That would make {existing.quantity:,} + {item.quantity:,}, over the 1,000,000 limit."
                existing.quantity = total
                return None
        if len(side) >= MAX_ITEMS:
            return f"You can add up to {MAX_ITEMS} items per side."
        side.append(item)
        return None

    async def submit_item(
        self,
        interaction: discord.Interaction,
        raw_name: str,
        raw_quantity: str,
        catalog_id: int | None,
    ) -> None:
        try:
            name = clean_item_name(raw_name)
            quantity = parse_quantity(raw_quantity)
        except ValueError as exc:
            await tell(interaction, str(exc))
            return
        error = self.add_item_to_side(Item(name, quantity, catalog_id))
        if error:
            await tell(interaction, error)
            return
        self.mode = "list"
        await self.show(interaction)

    # -- rendering

    def preview_embed(self, banner: str | None, vouches: int) -> discord.Embed:
        now = int(datetime.now(timezone.utc).timestamp())
        trade = {
            "id": None,
            "status": "OPEN",
            "note": self.note,
            "poster_id": self.user.id,
            "created_at": now,
            "expires_at": now + LISTING_LIFETIME_SECONDS,
        }
        rows = [
            {"side": side, "position": n, "name": i.name, "quantity": i.quantity}
            for side in ("OFFER", "REQUEST")
            for n, i in enumerate(self.items[side])
        ]
        return build_trade_embed(
            trade, rows, poster=self.user, vouches=vouches, banner=banner
        )

    def _lines(self, side: str) -> str:
        items = self.items[side]
        if not items:
            return "Nothing added yet."
        return "\n".join(
            f"{n}. {i.quantity:,}× {safe(i.name)}" for n, i in enumerate(items, start=1)
        )

    async def render(self) -> discord.Embed:
        self.clear_items()
        if self.mode == "preview":
            banner = (await self.db.get_setting(self.guild_id, BANNER_SETTING)) or None
            vouches = await self.db.vouch_count(self.guild_id, self.user.id)
            self._preview_buttons()
            return self.preview_embed(banner, vouches)

        side_text = "offering" if self.side == "OFFER" else "requesting"
        if self.mode == "note":
            embed = discord.Embed(
                title="Step 3 of 3 · Add a note (optional)",
                description=(
                    f"**Note:** {discord.utils.escape_mentions(self.note)}"
                    if self.note
                    else "Anything the other trader should know? You can skip this."
                ),
                color=EMBED_COLOR,
            )
            self._note_buttons()
            return embed

        step = 1 if self.side == "OFFER" else 2
        question = "What are you offering?" if self.side == "OFFER" else "What do you want in return?"
        embed = discord.Embed(
            title=f"Step {step} of 3 · {question}",
            description=f"**Items you're {side_text}** ({len(self.items[self.side])}/{MAX_ITEMS})\n"
            + self._lines(self.side),
            color=EMBED_COLOR,
        )
        if self.mode == "pick":
            await self._pick_controls(embed)
        elif self.mode == "remove":
            self._remove_controls()
        else:
            self._list_buttons()
        return embed

    def _button(self, label, style, handler, *, disabled=False, row=None) -> discord.ui.Button:
        button = discord.ui.Button(label=label, style=style, disabled=disabled, row=row)
        button.callback = handler
        return button

    def _select(self, key: str, placeholder: str, rows, selected: int | None, row: int):
        if not rows:
            return discord.ui.Select(
                placeholder=placeholder,
                options=[discord.SelectOption(label="(nothing here)", value="none")],
                disabled=True,
                row=row,
            )
        page_count = 1 if len(rows) <= 25 else -(-len(rows) // SELECT_PAGE_SIZE)
        page = self.pages[key] % page_count
        chunk = rows if page_count == 1 else rows[page * SELECT_PAGE_SIZE : (page + 1) * SELECT_PAGE_SIZE]
        options = [
            discord.SelectOption(label=r["name"][:100], value=str(r["id"]), default=r["id"] == selected)
            for r in chunk
        ]
        if page_count > 1:
            options.append(
                discord.SelectOption(
                    label=f"More… (page {page + 1} of {page_count})", value="more", emoji="➡️"
                )
            )
        select = discord.ui.Select(placeholder=placeholder, options=options, row=row)
        select.callback = lambda i, k=key, s=select: self._on_select(i, k, s)
        return select

    async def _pick_controls(self, embed: discord.Embed) -> None:
        categories = await self.db.catalog_children(self.guild_id, None)
        if categories:
            subs = await self.db.catalog_children(self.guild_id, self.cat_id) if self.cat_id else []
            items = await self.db.catalog_children(self.guild_id, self.sub_id) if self.sub_id else []
            self.add_item(self._select("cat", "Category", categories, self.cat_id, 0))
            if self.cat_id:
                self.add_item(self._select("sub", "Subcategory", subs, self.sub_id, 1))
            else:
                self.add_item(self._select("sub", "Pick a category first", [], None, 1))
            if self.sub_id:
                self.add_item(self._select("item", "Item", items, None, 2))
            else:
                self.add_item(self._select("item", "Pick a subcategory first", [], None, 2))
            embed.set_footer(text="Pick an item from the dropdowns, or type it yourself.")
        else:
            embed.set_footer(text="The catalog is empty, so type your item instead.")
        self.add_item(
            self._button("Type manually", discord.ButtonStyle.primary, self._open_manual, row=3)
        )
        if self.items[self.side]:
            self.add_item(self._button("Back", discord.ButtonStyle.secondary, self._to_list, row=3))
        elif self.side == "REQUEST":
            self.add_item(
                self._button("Back", discord.ButtonStyle.secondary, self._back_to_offer, row=3)
            )
        self.add_item(self._button("Cancel", discord.ButtonStyle.danger, self._cancel, row=3))

    def _list_buttons(self) -> None:
        count = len(self.items[self.side])
        if self.side == "REQUEST":
            self.add_item(self._button("Back", discord.ButtonStyle.secondary, self._back_to_offer))
        self.add_item(
            self._button(
                "Add another item", discord.ButtonStyle.secondary, self._to_pick,
                disabled=count >= MAX_ITEMS,
            )
        )
        self.add_item(
            self._button("Remove item", discord.ButtonStyle.secondary, self._to_remove, disabled=count == 0)
        )
        self.add_item(
            self._button("Next", discord.ButtonStyle.primary, self._next, disabled=count == 0)
        )
        self.add_item(self._button("Cancel", discord.ButtonStyle.danger, self._cancel))

    def _remove_controls(self) -> None:
        options = [
            discord.SelectOption(label=f"{i.quantity:,}× {i.name}"[:100], value=str(n))
            for n, i in enumerate(self.items[self.side])
        ]
        select = discord.ui.Select(placeholder="Which item should be removed?", options=options)
        select.callback = lambda i, s=select: self._on_remove(i, s)
        self.add_item(select)
        self.add_item(self._button("Back", discord.ButtonStyle.secondary, self._to_list))

    def _note_buttons(self) -> None:
        self.add_item(
            self._button(
                "Edit note" if self.note else "Add note",
                discord.ButtonStyle.primary,
                self._open_note,
            )
        )
        self.add_item(
            self._button(
                "Continue" if self.note else "Skip",
                discord.ButtonStyle.secondary,
                self._to_preview,
            )
        )
        self.add_item(self._button("Back", discord.ButtonStyle.secondary, self._back_to_request))
        self.add_item(self._button("Cancel", discord.ButtonStyle.danger, self._cancel))

    def _preview_buttons(self) -> None:
        self.add_item(self._button("Post", discord.ButtonStyle.success, self._post))
        self.add_item(self._button("Edit", discord.ButtonStyle.secondary, self._edit))
        self.add_item(self._button("Cancel", discord.ButtonStyle.danger, self._cancel))

    # -- handlers

    async def _go(self, interaction: discord.Interaction, mode: str, side: str | None = None) -> None:
        self.mode = mode
        if side:
            self.side = side
        await self.show(interaction)

    async def _on_select(self, interaction: discord.Interaction, key: str, select: discord.ui.Select) -> None:
        value = select.values[0]
        if value == "more":
            self.pages[key] += 1
            await self.show(interaction)
            return
        chosen = int(value)
        if key == "cat":
            self.cat_id, self.sub_id = chosen, None
            self.pages["sub"] = self.pages["item"] = 0
            await self.show(interaction)
        elif key == "sub":
            self.sub_id = chosen
            self.pages["item"] = 0
            await self.show(interaction)
        else:
            row = await self.db.catalog_get(self.guild_id, chosen)
            if row is None or row["kind"] != "item":
                await tell(interaction, "That item was just removed. Pick another one.")
                return
            await interaction.response.send_modal(QuantityModal(self, row["name"], row["id"]))

    async def _open_manual(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(ManualModal(self))

    async def _open_note(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(NoteModal(self))

    async def _to_pick(self, interaction: discord.Interaction) -> None:
        await self._go(interaction, "pick")

    async def _to_list(self, interaction: discord.Interaction) -> None:
        await self._go(interaction, "list")

    async def _to_remove(self, interaction: discord.Interaction) -> None:
        await self._go(interaction, "remove")

    async def _on_remove(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        index = int(select.values[0])
        side = self.items[self.side]
        if 0 <= index < len(side):
            del side[index]
        await self._go(interaction, "list" if side else "pick")

    async def _back_to_offer(self, interaction: discord.Interaction) -> None:
        await self._go(interaction, "list", "OFFER")

    async def _back_to_request(self, interaction: discord.Interaction) -> None:
        await self._go(interaction, "list", "REQUEST")

    async def _edit(self, interaction: discord.Interaction) -> None:
        await self._go(interaction, "list", "OFFER")

    async def _to_preview(self, interaction: discord.Interaction) -> None:
        await self._go(interaction, "preview")

    async def _next(self, interaction: discord.Interaction) -> None:
        if not self.items[self.side]:
            await tell(interaction, "Add at least one item first.")
            return
        if self.side == "OFFER":
            await self._go(interaction, "list" if self.items["REQUEST"] else "pick", "REQUEST")
        else:
            await self._go(interaction, "note")

    async def _cancel(self, interaction: discord.Interaction) -> None:
        self.finish()
        await interaction.response.edit_message(
            content="Trade cancelled. Nothing was posted.", embed=None, view=None
        )

    async def _post(self, interaction: discord.Interaction) -> None:
        if self.posting:
            await tell(interaction, "Already posting, one moment.")
            return
        if not (self.items["OFFER"] and self.items["REQUEST"]):
            await tell(interaction, "A trade needs at least one item on each side.")
            return
        self.posting = True
        await interaction.response.defer()
        try:
            ok, result = await self.cog.publish(self)
        except Exception:
            self.posting = False
            raise
        if not ok:
            self.posting = False
            await interaction.followup.send(result, ephemeral=True)
            return
        self.finish()
        await interaction.edit_original_response(
            content=f"✅ Your trade is live: {result}", embed=None, view=None
        )


# ---------------------------------------------------------------- cog


class Trades(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.db = bot.db
        self.builders: dict[int, TradeBuilder] = {}

    async def cog_unload(self) -> None:
        for builder in list(self.builders.values()):
            builder.stop()
        self.builders.clear()

    def release(self, builder: TradeBuilder) -> None:
        if self.builders.get(builder.user.id) is builder:
            del self.builders[builder.user.id]

    # -- posts

    def post_view(self, trade_id: int) -> discord.ui.View:
        view = discord.ui.View(timeout=None)
        view.add_item(AcceptButton(trade_id))
        view.add_item(DeleteButton(trade_id))
        return view

    async def custom_banner(self, guild_id: int) -> str | None:
        """The server's own banner URL from /setup banner, or None for Bread's banners."""
        return (await self.db.get_setting(guild_id, BANNER_SETTING)) or None

    async def trade_embed(
        self, trade: Mapping, items: Sequence[Mapping], banner_name: str = branding.TRADE_BANNER
    ) -> discord.Embed:
        """The embed for a trade. Whoever sends it must attach the banner file (see
        branding.banner_files) when the server has no custom banner."""
        guild = self.bot.get_guild(trade["guild_id"])
        poster = guild.get_member(trade["poster_id"]) if guild else None
        custom = await self.custom_banner(trade["guild_id"])
        return build_trade_embed(
            trade,
            items,
            poster=poster,
            vouches=await self.db.vouch_count(trade["guild_id"], trade["poster_id"]),
            banner=branding.banner_ref(banner_name, custom),
        )

    def _post_message(self, trade: Mapping) -> discord.PartialMessage | None:
        if not trade["channel_id"] or not trade["message_id"]:
            return None
        channel = self.bot.get_channel(trade["channel_id"])
        if not isinstance(channel, discord.TextChannel):
            return None
        return channel.get_partial_message(trade["message_id"])

    async def refresh_post(self, trade_id: int) -> bool:
        """Re-render a trade's post. Buttons only show while the trade is OPEN."""
        trade = await self.db.get_trade(trade_id)
        message = self._post_message(trade) if trade else None
        if message is None:
            return False
        embed = await self.trade_embed(trade, await self.db.get_trade_items(trade_id))
        view = self.post_view(trade_id) if trade["status"] == "OPEN" else None
        try:
            await message.edit(embed=embed, view=view)
        except discord.HTTPException:
            log.warning("Could not update post for trade %s", trade_id, exc_info=True)
            return False
        finally:
            if view is not None:
                view.stop()
        return True

    async def remove_post(self, trade_id: int) -> None:
        """Delete a trade's post, or mark it deleted if Discord won't let us delete it."""
        trade = await self.db.get_trade(trade_id)
        message = self._post_message(trade) if trade else None
        if message is None:
            return
        try:
            await message.delete()
        except discord.HTTPException:
            log.warning("Could not delete post for trade %s", trade_id, exc_info=True)
            await self.refresh_post(trade_id)

    async def publish(self, builder: TradeBuilder) -> tuple[bool, str]:
        """Post the builder's trade. Returns (True, jump_url) or (False, user-facing reason)."""
        settings = self.bot.settings_for(builder.guild_id)
        guild = self.bot.get_guild(builder.guild_id)
        channel = guild.get_channel(settings.trade_channel_id) if guild and settings else None
        if not isinstance(channel, discord.TextChannel):
            log.error("Guild %s has no usable trade channel", builder.guild_id)
            return False, (
                "I can't find the trade channel. Please tell staff to run `/setup start` again."
            )
        perms = channel.permissions_for(guild.me)
        if not (
            perms.view_channel and perms.send_messages and perms.embed_links and perms.attach_files
        ):
            log.error("Missing send/embed permissions in the trade channel")
            return False, "I can't post in the trade channel right now. Please tell staff."

        def rows(side: str) -> list[tuple[str, int, int | None]]:
            return [(i.name, i.quantity, i.catalog_id) for i in builder.items[side]]

        try:
            trade_id = await self.db.create_trade(
                builder.guild_id,
                builder.user.id,
                builder.note,
                rows("OFFER"),
                rows("REQUEST"),
                max_active=MAX_ACTIVE_LISTINGS,
                cooldown_seconds=POST_COOLDOWN_SECONDS,
                lifetime_seconds=LISTING_LIFETIME_SECONDS,
            )
        except PostRefused as exc:
            return False, refusal_message(exc)

        trade = await self.db.get_trade(trade_id)
        embed = await self.trade_embed(trade, await self.db.get_trade_items(trade_id))
        view = self.post_view(trade_id)
        try:
            message = await channel.send(
                embed=embed,
                view=view,
                files=branding.banner_files(
                    branding.TRADE_BANNER, await self.custom_banner(builder.guild_id)
                ),
            )
        except discord.HTTPException:
            log.error("Could not send post for trade %s", trade_id, exc_info=True)
            # Don't make the user wait out a cooldown for a post that never appeared.
            await self.db.transition_trade(trade_id, "OPEN", "DELETED")
            await self.db.clear_cooldown(builder.guild_id, builder.user.id, "post")
            return False, "I couldn't post your trade. Please try again."
        finally:
            view.stop()
        await self.db.set_trade_message(trade_id, channel.id, message.id)
        # The post was live before we recorded its message id, so someone may have accepted
        # (or the poster left or got banned) in that gap. Those changes couldn't find the
        # post to update, so catch it up now instead of leaving a dead Accept button.
        current = await self.db.get_trade(trade_id)
        if current is not None and current["status"] != "OPEN":
            if current["status"] == "DELETED":
                await self.remove_post(trade_id)
            else:
                await self.refresh_post(trade_id)
            return True, message.jump_url
        self.bot.dispatch("trade_posted", trade_id)
        return True, message.jump_url

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        """A poster who leaves takes their open listings with them."""
        for trade in await self.db.open_trades_by_poster(member.guild.id, member.id):
            if await self.db.transition_trade(trade["id"], "OPEN", "DELETED"):
                await self.remove_post(trade["id"])

    # -- Create Trade

    async def posting_problem(self, guild_id: int, user_id: int) -> str | None:
        """Why this user can't post right now, or None. Re-checked atomically when posting."""
        if await self.db.is_banned(guild_id, user_id):
            return refusal_message(PostRefused("banned"))
        if await self.db.count_active_listings(guild_id, user_id) >= MAX_ACTIVE_LISTINGS:
            return refusal_message(PostRefused("limit"))
        wait = await self.db.cooldown_remaining(guild_id, user_id, "post")
        if wait > 0:
            return refusal_message(PostRefused("cooldown", wait))
        return None

    async def start_builder(self, interaction: discord.Interaction) -> None:
        if not in_guild(interaction):
            await tell(interaction, "You can only trade inside the server.")
            return
        if self.bot.settings_for(interaction.guild_id) is None:
            await tell(interaction, NOT_SET_UP)
            return
        problem = await self.posting_problem(interaction.guild_id, interaction.user.id)
        if problem:
            await tell(interaction, problem)
            return
        previous = self.builders.pop(interaction.user.id, None)
        if previous:
            previous.stop()
        builder = TradeBuilder(self, interaction)
        self.builders[interaction.user.id] = builder
        try:
            embed = await builder.render()
            await interaction.response.send_message(embed=embed, view=builder, ephemeral=True)
        except BaseException:
            builder.finish()
            raise

    # -- Accept

    async def accept(self, interaction: discord.Interaction, trade_id: int) -> None:
        if not in_guild(interaction):
            await tell(interaction, "You can only trade inside the server.")
            return
        trade = await self.db.get_trade(trade_id)
        if trade is None or trade["guild_id"] != interaction.guild_id:
            await tell(interaction, "That trade doesn't exist any more.")
            return
        if interaction.user.id == trade["poster_id"]:
            await tell(interaction, "You can't accept your own trade.")
            return
        if await self.db.is_banned(interaction.guild_id, interaction.user.id):
            await tell(interaction, refusal_message(PostRefused("banned")))
            return
        if trade["status"] != "OPEN":
            await tell(interaction, "Sorry, this trade is no longer available.")
            return
        if trade["expires_at"] <= int(time.time()):
            # Not swept yet (for example, it ran out while the bot was offline).
            await tell(interaction, "Sorry, this listing has expired.")
            return
        tickets = self.bot.get_cog("Tickets")
        start = getattr(tickets, "start_ticket", None)
        if start is None:
            await tell(interaction, "Accepting trades isn't switched on yet. Check back soon!")
            return
        await start(interaction, trade)

    # -- Delete

    async def begin_delete(self, interaction: discord.Interaction, trade_id: int) -> None:
        if not in_guild(interaction):
            await tell(interaction, "You can only trade inside the server.")
            return
        trade = await self.db.get_trade(trade_id)
        if trade is None or trade["guild_id"] != interaction.guild_id:
            await tell(interaction, "That trade doesn't exist any more.")
            return
        if interaction.user.id != trade["poster_id"]:
            await tell(interaction, "Only the poster can delete this trade.")
            return
        if trade["status"] == "IN_TICKET":
            await tell(
                interaction,
                "Someone accepted this trade, so it's in a ticket now. Use **Cancel Trade** there.",
            )
            return
        if trade["status"] != "OPEN":
            await tell(interaction, "This trade is already closed.")
            return
        await interaction.response.send_message(
            f"Delete trade #{trade_id}? This can't be undone.",
            view=ConfirmDelete(self, trade_id, interaction.user.id),
            ephemeral=True,
        )


async def setup(bot: commands.Bot) -> None:
    bot.add_dynamic_items(CreateTradeButton, AcceptButton, DeleteButton)
    await bot.add_cog(Trades(bot))
