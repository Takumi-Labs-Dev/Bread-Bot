"""Trade tickets: accepting, private channels, vouching, completing, cancelling,
closing and calling staff.

Contract:
- Tickets.end_cancelled(ticket_id, reopen=..., notice=...) cancels an active ticket.
- Tickets.update_ticket_message(ticket_id) re-renders the ticket's first message.
- Tickets.save_transcript(ticket, channel) uploads a transcript to the log channel.
- Tickets.finish_completion(ticket_id) does everything after a trade completes: updates
  the original post and the ticket message, reveals the vouches, saves the transcript.
- Ticket buttons carry both IDs: bread:ticket:<action>:<trade_id>:<ticket_id>. The
  ticket ID stops a button in an old, cancelled ticket from touching a newer one.

Vouching: the Vouch button opens a modal; the modal's submit is what writes, through
Database.add_vouch, which does every check and the completion in one transaction.
A vouch is stored the moment it's given but only counts once its trade is COMPLETED
(Database.vouch_count), and cancelling the ticket deletes the pending vouches.
"""

import asyncio
import io
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

import discord
from discord.ext import commands

import branding
from cogs.admin import is_staff_or_admin
from cogs.trades import friendly_errors, in_guild, report_error, safe, tell
from database import MAX_VOUCH_COMMENT

log = logging.getLogger("bread.tickets")

CALL_STAFF_COOLDOWN_SECONDS = 300
CLOSE_DELAY_SECONDS = 5
MAX_TRANSCRIPT_MESSAGES = 10_000
MAX_TRANSCRIPT_BYTES = 7_500_000

TICKET_BUTTONS = {
    "vouch": ("Vouch", "⭐", discord.ButtonStyle.success),
    "cancel": ("Cancel Trade", "✖️", discord.ButtonStyle.danger),
    "staff": ("Call Staff", "🛎️", discord.ButtonStyle.secondary),
    "close": ("Close Ticket", "🔒", discord.ButtonStyle.secondary),
    "resolve": ("Resolve", "🛠️", discord.ButtonStyle.secondary),  # staff only
}


# ---------------------------------------------------------------- helpers


def parse_rating(raw: str) -> int:
    """A single digit from 1 to 5. Raises ValueError with a user-facing message."""
    text = raw.strip()
    if len(text) != 1 or text not in "12345":
        raise ValueError("The rating must be a whole number from 1 to 5.")
    return int(text)


def clean_comment(raw: str) -> str:
    """A one-line comment of 1 to MAX_VOUCH_COMMENT characters. Raises ValueError."""
    comment = " ".join(raw.split())
    if not comment:
        raise ValueError("Please write a short comment about the trade.")
    if len(comment) > MAX_VOUCH_COMMENT:
        raise ValueError(f"Comments can be at most {MAX_VOUCH_COMMENT} characters.")
    return comment


# ---------------------------------------------------------------- buttons


class TicketButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"bread:ticket:(?P<action>vouch|cancel|staff|close|resolve):(?P<trade>[0-9]+):(?P<ticket>[0-9]+)",
):
    def __init__(
        self, action: str, trade_id: int, ticket_id: int, *, disabled: bool = False
    ) -> None:
        label, emoji, style = TICKET_BUTTONS[action]
        super().__init__(
            discord.ui.Button(
                label=label,
                emoji=emoji,
                style=style,
                disabled=disabled,
                custom_id=f"bread:ticket:{action}:{trade_id}:{ticket_id}",
            )
        )
        self.action = action
        self.trade_id = trade_id
        self.ticket_id = ticket_id

    @classmethod
    async def from_custom_id(
        cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match, /
    ) -> "TicketButton":
        return cls(match["action"], int(match["trade"]), int(match["ticket"]))

    @friendly_errors
    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.client.get_cog("Tickets").handle_button(
            interaction, self.action, self.trade_id, self.ticket_id
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await report_error(interaction, error)


class VouchModal(discord.ui.Modal):
    """Rating and comment. Nothing is saved until this is submitted, and the target is
    never part of the form: Database.add_vouch always picks the other trader."""

    def __init__(self, trade_id: int, ticket_id: int) -> None:
        super().__init__(title="Vouch for your trading partner")
        self.trade_id = trade_id
        self.ticket_id = ticket_id
        self.rating = discord.ui.TextInput(
            label="Rating (1 to 5)",
            placeholder="5 = great, 1 = bad",
            min_length=1,
            max_length=1,
        )
        self.comment = discord.ui.TextInput(
            label="Comment",
            style=discord.TextStyle.paragraph,
            placeholder="How did the trade go?",
            min_length=1,
            max_length=MAX_VOUCH_COMMENT,
        )
        self.add_item(self.rating)
        self.add_item(self.comment)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.client.get_cog("Tickets").submit_vouch(
            interaction, self.trade_id, self.ticket_id, self.rating.value, self.comment.value
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await report_error(interaction, error)


class ConfirmView(discord.ui.View):
    """Ephemeral yes/no prompt for the person who pressed a ticket button."""

    def __init__(
        self,
        user_id: int,
        action: Callable[[discord.Interaction], Awaitable[None]],
        *,
        yes: str = "Yes",
    ) -> None:
        super().__init__(timeout=60)
        self.user_id = user_id
        self.action = action
        self.confirm.label = yes

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.user_id and in_guild(interaction):
            return True
        await tell(interaction, "This prompt isn't yours.")
        return False

    async def on_error(
        self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item
    ) -> None:
        await report_error(interaction, error)

    @discord.ui.button(label="Yes", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.stop()
        await self.action(interaction)

    @discord.ui.button(label="No", style=discord.ButtonStyle.secondary)
    async def decline(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content="Okay, nothing changed.", view=None)


# ---------------------------------------------------------------- cog


class Tickets(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.db = bot.db
        self._reconciled = False
        # Tickets whose completion steps are running, so a startup repair can't
        # run them a second time alongside the vouch that just completed the trade.
        self._finishing: set[int] = set()

    # -- helpers

    @property
    def trades(self):
        return self.bot.get_cog("Trades")

    def ticket_view(self, ticket) -> discord.ui.View:
        ended = ticket["status"] != "ACTIVE"
        view = discord.ui.View(timeout=None)
        for action in TICKET_BUTTONS:
            view.add_item(
                TicketButton(
                    action,
                    ticket["trade_id"],
                    ticket["id"],
                    disabled=ended and action in ("vouch", "cancel", "resolve"),
                )
            )
        return view

    async def ticket_embed(self, ticket) -> discord.Embed:
        trade = await self.db.get_trade(ticket["trade_id"])
        items = await self.db.get_trade_items(ticket["trade_id"])
        embed = await self.trades.trade_embed(trade, items, branding.TICKET_BANNER)
        if ticket["status"] != "CANCELLED":
            # Who has vouched, never what they said: ratings stay hidden until the trade
            # completes, so nobody can retaliate against a rating they've already seen.
            done = {v["voucher_id"] for v in await self.db.ticket_vouches(ticket["id"])}
            embed.add_field(
                name="Vouching",
                value="\n".join(
                    f"{'✅' if user_id in done else '⏳'} <@{user_id}>"
                    for user_id in (ticket["poster_id"], ticket["accepter_id"])
                ),
                inline=False,
            )
        embed.set_footer(text=f"Ticket: {ticket['status'].title()}")
        return embed

    async def find_member(self, guild: discord.Guild, user_id: int) -> discord.Member | None:
        """The member, or None if they've left. Other Discord errors propagate."""
        member = guild.get_member(user_id)
        if member is not None:
            return member
        try:
            return await guild.fetch_member(user_id)
        except discord.NotFound:
            return None

    def ticket_channel(self, ticket) -> discord.TextChannel | None:
        if not ticket["channel_id"]:
            return None
        channel = self.bot.get_channel(ticket["channel_id"])
        return channel if isinstance(channel, discord.TextChannel) else None

    async def notify(self, ticket, text: str) -> None:
        """Post a notice in the ticket channel, pinging only the two traders."""
        channel = self.ticket_channel(ticket)
        if channel is None:
            return
        mentions = discord.AllowedMentions(
            users=[discord.Object(id=ticket["poster_id"]), discord.Object(id=ticket["accepter_id"])],
            roles=False,
            everyone=False,
        )
        try:
            await channel.send(text, allowed_mentions=mentions)
        except discord.HTTPException:
            log.warning("Could not post notice in ticket %s", ticket["id"], exc_info=True)

    async def log_event(self, guild_id: int, text: str) -> None:
        channel = self.bot.log_channel_for(guild_id)
        if channel is None:
            log.warning("Guild %s has no log channel I can see: %s", guild_id, text)
            return
        try:
            await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            log.warning("Could not write to the log channel", exc_info=True)

    async def update_ticket_message(self, ticket_id: int) -> None:
        """Re-render the ticket's first message (embed and buttons) from the database."""
        ticket = await self.db.get_ticket(ticket_id)
        channel = self.ticket_channel(ticket) if ticket else None
        if channel is None or not ticket["message_id"]:
            return
        view = self.ticket_view(ticket)
        try:
            await channel.get_partial_message(ticket["message_id"]).edit(
                embed=await self.ticket_embed(ticket), view=view
            )
        except discord.HTTPException:
            log.warning("Could not update ticket message %s", ticket_id, exc_info=True)
        finally:
            view.stop()

    async def end_cancelled(self, ticket_id: int, *, reopen: bool, notice: str) -> bool:
        """Cancel an active ticket. Returns False if someone else already ended it."""
        ticket = await self.db.get_ticket(ticket_id)
        if ticket is None or not await self.db.cancel_ticket(ticket_id, reopen=reopen):
            return False
        if reopen:
            await self.trades.refresh_post(ticket["trade_id"])
        else:
            await self.trades.remove_post(ticket["trade_id"])
        ticket = await self.db.get_ticket(ticket_id)
        await self.update_ticket_message(ticket_id)
        await self.notify(ticket, notice)
        outcome = "the listing is open again" if reopen else "the listing was removed"
        await self.log_event(ticket["guild_id"], f"Trade #{ticket['trade_id']} (ticket {ticket_id}) was cancelled; {outcome}.")
        return True

    async def save_transcript(self, ticket, channel: discord.TextChannel) -> bool:
        """Upload a text transcript of the channel to the log channel. True on success."""
        log_channel = self.bot.log_channel_for(ticket["guild_id"])
        if log_channel is None:
            log.error("Can't save transcript: guild %s has no log channel I can see", ticket["guild_id"])
            return False
        lines = [
            f"Trade #{ticket['trade_id']} · ticket {ticket['id']} · status {ticket['status']}",
            f"Poster: {ticket['poster_id']}  Accepter: {ticket['accepter_id']}",
            "-" * 60,
        ]
        try:
            async for message in channel.history(limit=MAX_TRANSCRIPT_MESSAGES, oldest_first=True):
                stamp = message.created_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                author = " ".join(str(message.author).split())
                content = (message.content or "").replace("\n", "\n    ")
                lines.append(f"[{stamp} UTC] {author} ({message.author.id}): {content}")
                # Bread's own banner images are decoration, not part of the conversation.
                lines.extend(
                    f"    [attachment] {a.url}"
                    for a in message.attachments
                    if a.filename not in branding.DECORATION
                )
                lines.extend(
                    f"    [embed] {e.title or e.description or 'embed'}"[:300] for e in message.embeds
                )
            data = "\n".join(lines).encode("utf-8", errors="replace")
            if len(data) > MAX_TRANSCRIPT_BYTES:
                data = data[:MAX_TRANSCRIPT_BYTES] + b"\n[transcript truncated]"
            await log_channel.send(
                f"📄 Transcript for trade #{ticket['trade_id']} ({ticket['status'].lower()}).",
                file=discord.File(
                    io.BytesIO(data), filename=f"trade-{ticket['trade_id']}-ticket-{ticket['id']}.txt"
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            log.error("Could not save transcript for ticket %s", ticket["id"], exc_info=True)
            return False
        await self.db.mark_transcript_saved(ticket["id"])
        return True

    async def _best_effort(self, what: str, step: Awaitable[object]) -> None:
        """Run one step of a longer job. A failure is logged and the job carries on."""
        try:
            await step
        except Exception:
            log.exception("Could not %s", what)

    async def finish_completion(
        self, ticket_id: int, *, resolved_by: int | None = None, announce: bool = True
    ) -> None:
        """Everything that follows a trade becoming COMPLETED.

        The status change itself is already committed (Database.add_vouch or
        resolve_ticket). This updates the original post and the ticket message, reveals
        the vouches in the ticket, saves the transcript and writes to the log channel.
        Each step is independent, so one failing doesn't skip the rest. announce=False
        is for the startup repair, which skips the messages that might already exist.
        """
        if ticket_id in self._finishing:
            return
        self._finishing.add(ticket_id)
        try:
            ticket = await self.db.get_ticket(ticket_id)
            if ticket is None or ticket["status"] != "COMPLETED":
                return
            channel = self.ticket_channel(ticket)
            await self._best_effort(
                "update the original post", self.trades.refresh_post(ticket["trade_id"])
            )
            await self._best_effort("update the ticket message", self.update_ticket_message(ticket_id))
            if announce and channel is not None:
                await self._best_effort(
                    "announce the completion", self._announce_completion(ticket, channel, resolved_by)
                )
            # After the announcement, so the transcript includes it.
            saved = channel is not None and await self.save_transcript(ticket, channel)
            if announce:
                how = f"resolved by <@{resolved_by}>" if resolved_by else "both traders vouched"
                note = "" if saved else " I couldn't save its transcript; closing the ticket will try again."
                await self.log_event(ticket["guild_id"], f"✅ Trade #{ticket['trade_id']} completed ({how}).{note}")
            elif not saved:
                log.warning("Transcript for completed ticket %s is still not saved", ticket_id)
        finally:
            self._finishing.discard(ticket_id)

    async def _announce_completion(
        self, ticket, channel: discord.TextChannel, resolved_by: int | None
    ) -> None:
        vouches = await self.db.ticket_vouches(ticket["id"])
        lines = [f"✅ **Trade #{ticket['trade_id']} is complete!**"]
        lines += [
            f"⭐ <@{v['voucher_id']}> → <@{v['target_id']}>: **{v['rating']}/5** · {safe(v['comment'])}"
            for v in vouches
        ]
        if resolved_by is not None:
            vouched = {v["voucher_id"] for v in vouches}
            for user_id in (ticket["poster_id"], ticket["accepter_id"]):
                if user_id not in vouched:
                    lines.append(
                        f"<@{user_id}> didn't vouch, so staff (<@{resolved_by}>) resolved the trade. "
                        "Only the vouch above counts."
                    )
        lines.append("Press **Close Ticket** when you're finished here.")
        await channel.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())

    # -- accepting

    async def start_ticket(self, interaction: discord.Interaction, trade) -> None:
        """Called by the Accept button (cogs/trades.py) after its own checks."""
        guild = interaction.guild
        settings = self.bot.settings_for(guild.id)
        accepter = interaction.user
        await interaction.response.defer(ephemeral=True)

        category = guild.get_channel(settings.ticket_category_id) if settings else None
        staff_role = guild.get_role(settings.staff_role_id) if settings else None
        if not isinstance(category, discord.CategoryChannel) or staff_role is None:
            log.error("Guild %s: the ticket category or staff role is missing", guild.id)
            await interaction.followup.send(
                "Tickets aren't set up correctly. Please tell staff to run `/setup start` again.",
                ephemeral=True,
            )
            return
        perms = category.permissions_for(guild.me)
        if not (perms.view_channel and perms.manage_channels and perms.manage_roles):
            log.error("I need View Channel, Manage Channels and Manage Roles in the ticket category")
            await interaction.followup.send(
                "I can't create tickets right now. Please tell staff.", ephemeral=True
            )
            return

        poster = await self.find_member(guild, trade["poster_id"])
        if poster is None:
            if await self.db.transition_trade(trade["id"], "OPEN", "DELETED"):
                await self.trades.remove_post(trade["id"])
            await interaction.followup.send(
                "The person who posted this trade has left the server, so it was removed.",
                ephemeral=True,
            )
            return

        # The atomic step: of any number of simultaneous accepts, exactly one gets an ID.
        ticket_id = await self.db.open_ticket(trade["id"], accepter.id)
        if ticket_id is None:
            await interaction.followup.send(
                "Sorry, this trade is no longer available. Someone else may have just "
                "accepted it, or it expired.",
                ephemeral=True,
            )
            return

        trader_access = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            attach_files=True,
            embed_links=True,
        )
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            poster: trader_access,
            accepter: trader_access,
            staff_role: trader_access,
            guild.me: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                attach_files=True,
                embed_links=True,
                manage_channels=True,
            ),
        }
        channel = None
        try:
            channel = await guild.create_text_channel(
                name=f"trade-{trade['id']}",
                category=category,
                overwrites=overwrites,
                topic=f"Trade #{trade['id']} between two traders. Vouch after the exchange.",
                reason=f"Trade #{trade['id']} accepted by {accepter}",
            )
            await self.db.set_ticket_channel(ticket_id, channel.id)
            ticket = await self.db.get_ticket(ticket_id)
            view = self.ticket_view(ticket)
            try:
                message = await channel.send(
                    content=(
                        f"🍞 **Trade accepted!** {poster.mention} and {accepter.mention}, "
                        "you're connected.\nAgree on the details here, make the exchange, then each "
                        "press **Vouch** to rate the other trader. Need help? Press **Call Staff**. "
                        "If the trade falls through, you can both press **Cancel Trade**."
                    ),
                    embed=await self.ticket_embed(ticket),
                    view=view,
                    files=branding.message_files(
                        branding.TICKET_BANNER, await self.trades.custom_banner(guild.id)
                    ),
                    allowed_mentions=discord.AllowedMentions(
                        users=[poster, accepter], roles=False, everyone=False
                    ),
                )
            finally:
                view.stop()
            await self.db.set_ticket_message(ticket_id, message.id)
        except Exception:
            log.exception("Could not open ticket for trade %s; reopening the trade", trade["id"])
            # Put the trade back so someone else can take it.
            await self.db.cancel_ticket(ticket_id, reopen=True)
            if channel is not None:
                try:
                    await channel.delete(reason="Ticket setup failed")
                except discord.HTTPException:
                    log.warning("Could not delete half-made ticket channel", exc_info=True)
            await interaction.followup.send(
                "I couldn't create the ticket. The trade is still open, please try again.",
                ephemeral=True,
            )
            return

        await self.trades.refresh_post(trade["id"])
        await interaction.followup.send(f"✅ Ticket created: {channel.mention}", ephemeral=True)

    # -- ticket buttons

    async def handle_button(
        self, interaction: discord.Interaction, action: str, trade_id: int, ticket_id: int
    ) -> None:
        if not in_guild(interaction):
            await tell(interaction, "You can only use tickets inside the server.")
            return
        ticket = await self.db.get_ticket(ticket_id)
        if (
            ticket is None
            or ticket["trade_id"] != trade_id
            or ticket["guild_id"] != interaction.guild_id
            or interaction.channel_id != ticket["channel_id"]
        ):
            await tell(interaction, "This ticket isn't valid any more.")
            return
        trader = interaction.user.id in (ticket["poster_id"], ticket["accepter_id"])
        staff = is_staff_or_admin(interaction)
        if not (trader or staff):
            await tell(interaction, "Only the two traders and staff can use these buttons.")
            return

        if action == "vouch":
            await self.on_vouch(interaction, ticket, trader)
        elif action == "cancel":
            await self.on_cancel(interaction, ticket, trader)
        elif action == "staff":
            await self.on_call_staff(interaction, ticket)
        elif action == "close":
            await self.on_close(interaction, ticket, trader, staff)
        elif action == "resolve":
            await self.on_resolve(interaction, ticket, trader, staff)

    # -- vouching

    async def on_vouch(self, interaction: discord.Interaction, ticket, trader: bool) -> None:
        """The Vouch button. Checks only to be friendly; submit_vouch is what enforces."""
        if not trader:
            await tell(interaction, "Only the two traders can vouch.")
            return
        if ticket["status"] != "ACTIVE":
            await tell(interaction, f"This trade is already {ticket['status'].lower()}.")
            return
        vouches = await self.db.ticket_vouches(ticket["id"])
        if any(v["voucher_id"] == interaction.user.id for v in vouches):
            other = (
                ticket["accepter_id"]
                if interaction.user.id == ticket["poster_id"]
                else ticket["poster_id"]
            )
            await tell(
                interaction,
                f"You already vouched. The trade completes when <@{other}> vouches too.",
            )
            return
        await interaction.response.send_modal(VouchModal(ticket["trade_id"], ticket["id"]))

    async def submit_vouch(
        self,
        interaction: discord.Interaction,
        trade_id: int,
        ticket_id: int,
        raw_rating: str,
        raw_comment: str,
    ) -> None:
        """The vouch modal was submitted. The only place a vouch is written."""
        if not in_guild(interaction):
            await tell(interaction, "You can only vouch inside the server.")
            return
        try:
            rating = parse_rating(raw_rating)
            comment = clean_comment(raw_comment)
        except ValueError as exc:
            await tell(interaction, f"{exc} Press **Vouch** to try again.")
            return
        ticket = await self.db.get_ticket(ticket_id)
        if (
            ticket is None
            or ticket["trade_id"] != trade_id
            or ticket["guild_id"] != interaction.guild_id
            or interaction.channel_id != ticket["channel_id"]
        ):
            await tell(interaction, "This ticket isn't valid any more.")
            return

        await interaction.response.defer(ephemeral=True)
        # Who may vouch, for whom, once, and only while the ticket is active, is all
        # decided inside this one call.
        result = await self.db.add_vouch(ticket_id, interaction.user.id, rating, comment)

        if result.status == "not_trader":
            await tell(interaction, "Only the two traders can vouch.")
        elif result.status == "duplicate":
            await tell(interaction, "You already vouched for this trade.")
        elif result.status == "ended":
            ticket = await self.db.get_ticket(ticket_id)
            await tell(
                interaction,
                f"This trade is already {ticket['status'].lower()}, so your vouch wasn't saved.",
            )
        elif result.status == "completed":
            await tell(interaction, "✅ Vouch saved. Both of you have vouched, so the trade is complete!")
            await self.finish_completion(ticket_id)
        else:
            await tell(
                interaction,
                f"✅ Vouch saved. It counts once <@{result.target_id}> vouches too "
                "(or if the trade is completed another way).",
            )
            await self.update_ticket_message(ticket_id)
            channel = self.ticket_channel(ticket)
            if channel is not None:
                try:
                    await channel.send(
                        f"⭐ {interaction.user.mention} has vouched. <@{result.target_id}>, "
                        "press **Vouch** when you're ready. Ratings are shown once you've both vouched.",
                        allowed_mentions=discord.AllowedMentions(
                            users=[discord.Object(id=result.target_id)], roles=False, everyone=False
                        ),
                    )
                except discord.HTTPException:
                    log.warning("Could not post vouch notice in ticket %s", ticket_id, exc_info=True)

    async def on_resolve(
        self, interaction: discord.Interaction, ticket, trader: bool, staff: bool
    ) -> None:
        """Staff completes a trade where one trader never vouches."""
        if not staff:
            await tell(interaction, "Only staff can resolve a trade.")
            return
        if trader:
            await tell(
                interaction, "You're one of the traders, so another staff member has to resolve this."
            )
            return
        if ticket["status"] != "ACTIVE":
            await tell(interaction, f"This trade is already {ticket['status'].lower()}.")
            return
        vouched = {v["voucher_id"] for v in await self.db.ticket_vouches(ticket["id"])}
        if not vouched:
            await tell(
                interaction,
                "Nobody has vouched yet, so there's nothing to resolve. "
                "Ask the traders to vouch, or cancel the trade.",
            )
            return
        waiting = ", ".join(
            f"<@{u}>" for u in (ticket["poster_id"], ticket["accepter_id"]) if u not in vouched
        )
        ticket_id = ticket["id"]

        async def action(i: discord.Interaction) -> None:
            await self._resolve(i, ticket_id)

        await interaction.response.send_message(
            f"Mark trade #{ticket['trade_id']} complete? {waiting} hasn't vouched. Only the vouch "
            "already given will count, and the listing won't reopen.",
            view=ConfirmView(interaction.user.id, action, yes="Yes, complete it"),
            ephemeral=True,
        )

    async def _resolve(self, interaction: discord.Interaction, ticket_id: int) -> None:
        await interaction.response.edit_message(content="Working…", view=None)
        if not is_staff_or_admin(interaction):  # the role may have changed since the prompt
            await interaction.edit_original_response(content="You don't have permission to do this.")
            return
        outcome = await self.db.resolve_ticket(ticket_id)
        if outcome == "completed":
            await interaction.edit_original_response(content="Trade marked complete.")
            await self.finish_completion(ticket_id, resolved_by=interaction.user.id)
        elif outcome == "no_vouches":
            await interaction.edit_original_response(
                content="Nobody has vouched, so there's nothing to resolve. Cancel the trade instead."
            )
        else:
            await interaction.edit_original_response(content="This ticket was already ended.")

    async def on_call_staff(self, interaction: discord.Interaction, ticket) -> None:
        wait = await self.db.acquire_cooldown(
            ticket["guild_id"], 0, f"callstaff:{ticket['id']}", CALL_STAFF_COOLDOWN_SECONDS
        )
        if wait:
            await tell(
                interaction, f"Staff were already called. You can call again in {wait // 60 + 1} min."
            )
            return
        settings = self.bot.settings_for(ticket["guild_id"])
        if settings is None:
            await tell(interaction, "I can't reach staff right now. Please tell them directly.")
            return
        role_id = settings.staff_role_id
        await interaction.response.send_message(
            f"🛎️ <@&{role_id}>, {interaction.user.mention} needs help in this ticket.",
            allowed_mentions=discord.AllowedMentions(
                roles=[discord.Object(id=role_id)], users=False, everyone=False
            ),
        )

    async def on_cancel(self, interaction: discord.Interaction, ticket, trader: bool) -> None:
        if ticket["status"] != "ACTIVE":
            await tell(interaction, f"This trade is already {ticket['status'].lower()}.")
            return
        ticket_id = ticket["id"]
        if trader:
            is_poster = interaction.user.id == ticket["poster_id"]
            if ticket["poster_cancel_confirmed" if is_poster else "accepter_cancel_confirmed"]:
                other = ticket["accepter_id"] if is_poster else ticket["poster_id"]
                await tell(
                    interaction, f"You already asked to cancel. Waiting for <@{other}> to agree."
                )
                return
            prompt = "Cancel this trade? The other trader has to agree too, then the listing reopens."

            async def action(i: discord.Interaction) -> None:
                await self._trader_cancel(i, ticket_id)

        else:
            prompt = "Cancel this trade as staff? The listing will reopen."

            async def action(i: discord.Interaction) -> None:
                await i.response.edit_message(content="Cancelling…", view=None)
                done = await self.end_cancelled(
                    ticket_id,
                    reopen=True,
                    notice=f"Staff ({i.user.mention}) cancelled this trade. The listing is open again.",
                )
                await i.edit_original_response(
                    content="Trade cancelled." if done else "This ticket was already ended."
                )

        await interaction.response.send_message(
            prompt, view=ConfirmView(interaction.user.id, action, yes="Yes, cancel"), ephemeral=True
        )

    async def _trader_cancel(self, interaction: discord.Interaction, ticket_id: int) -> None:
        await interaction.response.edit_message(content="Working…", view=None)
        ticket = await self.db.confirm_cancel(ticket_id, interaction.user.id)
        if ticket is None:
            await interaction.edit_original_response(content="This ticket was already ended.")
            return
        if ticket["poster_cancel_confirmed"] and ticket["accepter_cancel_confirmed"]:
            done = await self.end_cancelled(
                ticket_id,
                reopen=True,
                notice="Both traders agreed, so this trade was cancelled. The listing is open again.",
            )
            await interaction.edit_original_response(
                content="Trade cancelled." if done else "This ticket was already ended."
            )
            return
        other = (
            ticket["accepter_id"] if interaction.user.id == ticket["poster_id"] else ticket["poster_id"]
        )
        await interaction.edit_original_response(content="Done. Waiting for the other trader to agree.")
        await self.notify(
            ticket,
            f"{interaction.user.mention} wants to cancel this trade. "
            f"<@{other}>, press **Cancel Trade** if you agree.",
        )

    async def on_close(
        self, interaction: discord.Interaction, ticket, trader: bool, staff: bool
    ) -> None:
        ticket_id = ticket["id"]
        if ticket["closed_at"]:
            await tell(interaction, "This ticket is already closed.")
            return
        if ticket["status"] == "ACTIVE":
            if not staff or trader:
                await tell(
                    interaction,
                    "Only staff can close a ticket that's still active. "
                    "Finish the trade, or both traders can cancel it.",
                )
                return
            prompt = (
                "Close this ticket? The trade isn't finished, so closing **cancels it and reopens "
                "the listing**. The channel will be deleted."
            )
        else:
            prompt = "Close this ticket? The channel will be deleted."

        async def action(i: discord.Interaction) -> None:
            await self._close(i, ticket_id)

        await interaction.response.send_message(
            prompt, view=ConfirmView(interaction.user.id, action, yes="Yes, close"), ephemeral=True
        )

    async def _close(self, interaction: discord.Interaction, ticket_id: int) -> None:
        await interaction.response.edit_message(content="Closing…", view=None)
        ticket = await self.db.get_ticket(ticket_id)
        if ticket is None or ticket["closed_at"]:
            await interaction.edit_original_response(content="This ticket is already closed.")
            return
        if ticket["status"] == "ACTIVE":
            await self.end_cancelled(
                ticket_id,
                reopen=True,
                notice=f"Staff ({interaction.user.mention}) closed this ticket, so the trade was "
                "cancelled and the listing is open again.",
            )
            ticket = await self.db.get_ticket(ticket_id)
        channel = self.ticket_channel(ticket)
        # A completed trade already has its transcript from completion time. If saving it
        # failed back then, this tries again before the channel is deleted.
        if channel is not None and not ticket["transcript_saved"]:
            if not await self.save_transcript(ticket, channel):
                await interaction.edit_original_response(
                    content="I couldn't save the transcript to the log channel, so I left the "
                    "ticket open. Ask staff to check my permissions there."
                )
                return
        if not await self.db.mark_ticket_closed(ticket_id):
            await interaction.edit_original_response(content="This ticket is already closed.")
            return
        if channel is None:
            await interaction.edit_original_response(content="Ticket closed.")
            return
        await self.notify(ticket, f"🔒 Closing this ticket in {CLOSE_DELAY_SECONDS} seconds.")
        await interaction.edit_original_response(content="Ticket closed.")
        await asyncio.sleep(CLOSE_DELAY_SECONDS)
        try:
            await channel.delete(reason=f"Ticket closed by {interaction.user}")
        except discord.HTTPException:
            log.error("Could not delete ticket channel %s", channel.id, exc_info=True)
            await self.log_event(ticket["guild_id"],
                f"I couldn't delete the channel for trade #{ticket['trade_id']}. Please delete it by hand."
            )
        await self.log_event(ticket["guild_id"],
            f"Ticket {ticket_id} for trade #{ticket['trade_id']} was closed by <@{interaction.user.id}>."
        )

    # -- leavers, deleted channels, offline changes

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        for ticket in await self.db.active_tickets_for_user(member.guild.id, member.id):
            await self._trader_left(ticket, member.id)

    async def _trader_left(self, ticket, user_id: int) -> None:
        if user_id == ticket["poster_id"]:
            await self.end_cancelled(
                ticket["id"],
                reopen=False,
                notice=f"<@{user_id}> left the server, so this trade was cancelled and the listing removed.",
            )
        else:
            await self.end_cancelled(
                ticket["id"],
                reopen=True,
                notice=f"<@{user_id}> left the server, so this trade was cancelled "
                "and the listing is open again.",
            )

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        ticket = await self.db.get_ticket_by_channel(channel.id)
        if ticket is None or ticket["closed_at"]:
            return  # not a ticket, or a channel the bot itself closed
        await self._channel_gone(ticket)

    async def _channel_gone(self, ticket) -> None:
        if ticket["status"] == "ACTIVE":
            await self.end_cancelled(
                ticket["id"],
                reopen=True,
                notice="The ticket channel was deleted, so the trade was cancelled.",
            )
            await self.log_event(ticket["guild_id"],
                f"The channel for trade #{ticket['trade_id']} was deleted by hand. "
                "The trade was cancelled and its listing reopened."
            )
        await self.db.mark_ticket_closed(ticket["id"])

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self._reconciled:
            return
        self._reconciled = True
        try:
            await self.reconcile()
        except Exception:
            log.exception("Startup reconciliation failed")

    async def reconcile(self) -> None:
        """Repair anything that changed while the bot was offline or crashed mid-accept."""
        fixed = 0
        for guild in self.bot.guilds:
            for ticket in await self.db.unclosed_tickets(guild.id):
                try:
                    fixed += await self._reconcile_ticket(guild, ticket)
                except discord.HTTPException:
                    log.warning(
                        "Could not check ticket %s; leaving it alone", ticket["id"], exc_info=True
                    )
            for trade in await self.db.stranded_trades(guild.id):
                if await self.db.transition_trade(trade["id"], "IN_TICKET", "OPEN"):
                    await self.trades.refresh_post(trade["id"])
                    fixed += 1
                    log.warning("Trade %s was stuck in a ticket with no ticket; reopened", trade["id"])
        log.info("Ticket check finished; repaired %d thing(s)", fixed)

    async def _channel_status(self, channel_id: int) -> bool | None:
        """True if the channel exists, False if it's gone, None if we can't tell."""
        if self.bot.get_channel(channel_id) is not None:
            return True
        try:
            await self.bot.fetch_channel(channel_id)
            return True
        except discord.NotFound:
            return False
        except discord.HTTPException:
            return None

    async def _reconcile_ticket(self, guild: discord.Guild, ticket) -> int:
        if not ticket["channel_id"]:
            # Crashed between accepting and creating the channel.
            if ticket["status"] == "ACTIVE":
                await self.end_cancelled(ticket["id"], reopen=True, notice="")
            await self.db.mark_ticket_closed(ticket["id"])
            return 1
        exists = await self._channel_status(ticket["channel_id"])
        if exists is None:
            return 0
        if not exists:
            await self._channel_gone(ticket)
            return 1
        if ticket["status"] == "COMPLETED":
            # The bot may have stopped right after the trade completed, before the post,
            # the ticket message and the transcript were done. Do those again.
            if ticket["transcript_saved"]:
                return 0
            await self.finish_completion(ticket["id"], announce=False)
            return 1
        if ticket["status"] != "ACTIVE":
            return 0
        for user_id in (ticket["poster_id"], ticket["accepter_id"]):
            if await self.find_member(guild, user_id) is None:
                await self._trader_left(ticket, user_id)
                return 1
        return 0


async def setup(bot: commands.Bot) -> None:
    bot.add_dynamic_items(TicketButton)
    await bot.add_cog(Tickets(bot))
