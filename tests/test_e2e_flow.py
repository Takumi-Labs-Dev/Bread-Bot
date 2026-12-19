"""The whole bot, end to end, against a fake Discord (see tests/e2e_support.py).

Every test here uses the real Bread bot, all cogs and a real SQLite database. Buttons on
existing messages are pressed through discord.py's own dispatcher, so these tests also
prove that posts, tickets and the panel keep working after a restart.
"""

import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import discord

from tests.e2e_support import TRADE_CHANNEL_ID, World, embed_text, forbidden, mention_problems
from tests.support import ACCEPTER, GUILD_ID, OUTSIDER, POSTER, STAFF

DAVE = 105  # has Gold bar on a wishlist
EVE = 106  # has Gold bar on a wishlist, but DMs are closed

NAME_RE = re.compile(r"^[-_\w]{1,32}$")


class E2EBase(unittest.IsolatedAsyncioTestCase):
    """The fake server, its members and the helpers. The tests are in E2E."""

    configured = True  # False: the bot joined, but nobody has run /setup start yet

    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for target in ("cogs.extras.WISHLIST_DM_DELAY_SECONDS", "cogs.tickets.CLOSE_DELAY_SECONDS"):
            patcher = patch(target, 0)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.expected_errors: list[str] = []
        self.world = World(Path(directory.name))
        self.world.configured = self.configured
        self.poster = self.world.add_member(POSTER)
        self.accepter = self.world.add_member(ACCEPTER)
        self.outsider = self.world.add_member(OUTSIDER)
        self.staff = self.world.add_member(STAFF, staff=True)
        self.dave = self.world.add_member(DAVE)
        self.eve = self.world.add_member(EVE)
        self.eve.send.side_effect = forbidden()
        await self.world.start()
        self.addAsyncCleanup(self.world.stop)

    async def asyncTearDown(self) -> None:
        unexpected = [
            r.getMessage() for r in self.world.errors.records
            if not any(r.getMessage().startswith(prefix) for prefix in self.expected_errors)
        ]
        self.assertEqual(unexpected, [], "errors were logged during the flow")

    # -- helpers

    def command(self, *path: str):
        command = self.world.bot.tree.get_command(path[0])
        for name in path[1:]:
            command = command.get_command(name)
        return command

    async def run_command(self, actor, *path: str, **kwargs):
        return await self.world.invoke(self.command(*path), actor, **kwargs)

    async def post_panel(self) -> None:
        await self.run_command(self.staff, "setup", "panel")
        self.panel = self.world.panel_channel.messages[-1]

    async def build_trade(
        self, user, *, offer=("Gold bar", "3"), request=("Bread", "5"), note: str | None = None
    ):
        """Create a trade through the builder, by typing items. Returns the post."""
        w = self.world
        i = await w.press(self.panel, "Create Trade", user)
        builder = i.response.view
        self.assertIsNotNone(builder, f"Create Trade said: {i.said!r}")
        for item in (offer, request):
            modal = (await w.click(builder, user, "Type manually")).response.modal
            await w.submit(modal, user, Item_name=item[0], Quantity=item[1])
            await w.click(builder, user, "Next")
        if note:
            modal = (await w.click(builder, user, "Add note")).response.modal
            await w.submit(modal, user, **{"Note_(optional)": note})
        else:
            await w.click(builder, user, "Skip")
        await w.click(builder, user, "Post")
        await w.settle()
        return self.trade_post_channel().messages[-1]

    def trade_post_channel(self):
        """Where trade posts land. A server that ran /setup start has its own."""
        return self.world.trade_channel

    async def accept(self, post, user):
        i = await self.world.press(post, "Accept", user)
        return i, self.world.guild.created[-1].channel if self.world.guild.created else None

    def vouch_inputs(self, rating: str, comment: str) -> dict:
        return {"Rating_(1_to_5)": rating, "Comment": comment}

    async def vouch(self, ticket_message, user, rating: str, comment: str):
        w = self.world
        i = await w.press(ticket_message, "Vouch", user)
        if i.response.modal is None:
            return i
        return await w.submit(
            i.response.modal, user, channel_id=ticket_message.channel.id,
            **self.vouch_inputs(rating, comment),
        )

    def dm_texts(self) -> list[tuple[str, object]]:
        found = []
        for member in (self.poster, self.accepter, self.outsider, self.staff, self.dave, self.eve):
            for call in member.send.await_args_list:
                text = "\n".join(
                    [str(call.args[0]) if call.args else str(call.kwargs.get("content") or "")]
                    + [embed_text(call.kwargs["embed"])] * bool(call.kwargs.get("embed"))
                )
                found.append((f"DM to {member.id}", text))
        return found


class E2E(E2EBase):
    # ------------------------------------------------------------ Discord limits

    async def test_slash_commands_exist_and_fit_discord_limits(self) -> None:
        spec = {
            ("item", "add"), ("item", "rename"), ("item", "remove"), ("item", "list"),
            ("item", "import"), ("setup", "start"), ("setup", "panel"), ("setup", "banner"), ("profile",),
            ("leaderboard",), ("search",), ("mytrades",), ("wishlist", "add"),
            ("wishlist", "remove"), ("wishlist", "list"), ("report",), ("tradeban",),
            ("tradeunban",), ("stats",),
        }
        for path in spec:
            self.assertIsNotNone(self.command(*path), f"/{' '.join(path)} is missing")
        self.assertIsNone(self.world.bot.tree.get_command("vouch"), "no vouch command may exist")

        def walk(payload, path=""):
            name = f"{path} {payload['name']}".strip()
            self.assertRegex(payload["name"], NAME_RE, name)
            self.assertEqual(payload["name"], payload["name"].lower(), name)
            self.assertTrue(1 <= len(payload["description"]) <= 100, f"{name}: description")
            options = payload.get("options", [])
            self.assertLessEqual(len(options), 25, name)
            optional_seen = False
            for option in options:
                if option["type"] in (1, 2):
                    walk(option, name)
                    continue
                self.assertTrue(1 <= len(option["description"]) <= 100, f"{name}.{option['name']}")
                if option.get("required"):
                    self.assertFalse(optional_seen, f"{name}: required option after optional")
                else:
                    optional_seen = True

        for command in self.world.bot.tree.get_commands():
            walk(command.to_dict(self.world.bot.tree))

    # ------------------------------------------------------------ the whole flow

    async def test_full_trade_lifecycle_across_restarts(self) -> None:
        w = self.world
        await self.run_command(self.staff, "setup", "banner", url="https://example.com/banner.png")
        await self.post_panel()
        self.assertEqual(self.panel.custom_ids, ["bread:create_trade"])

        # Wishlists: a match, a match with DMs closed, and the poster's own.
        await self.run_command(self.dave, "wishlist", "add", item="gold BAR")
        await self.run_command(self.eve, "wishlist", "add", item="Gold bar")
        await self.run_command(self.poster, "wishlist", "add", item="Gold bar")

        # The builder, from the panel, then the post.
        post = await self.build_trade(self.poster, note="Cheap! @everyone <@123456789012345678>")
        self.assertEqual(post.custom_ids, ["bread:trade:accept:1", "bread:trade:delete:1"])
        self.assertEqual(post.embed.title, "🍞 Trade #1")
        self.assertIn("**3×** Gold bar", post.field("🎁 Offering"))
        self.assertIn("**5×** Bread", post.field("🔎 Wants in return"))
        self.assertEqual(post.field("👤 Trader"), f"<@{POSTER}>")
        self.assertEqual(post.field("⭐ Reputation"), "0 vouches")
        self.assertIn("🟢 Open", post.embed.description)
        self.assertEqual(post.embed.image.url, "https://example.com/banner.png")
        self.assertIsNotNone(post.embed.timestamp)
        self.assertNotIn("@everyone", post.field("📝 Note"))
        self.assertEqual(self.dave.send.await_count, 1, "wishlist DM")
        self.assertEqual(self.eve.send.await_count, 1, "closed DMs are tried once and skipped")
        self.assertEqual(self.poster.send.await_count, 0, "poster isn't told about their own trade")

        await w.restart()  # the post must still work

        # Accept: wrong people first.
        i = await w.press(post, "Accept", self.poster)
        self.assertIn("can't accept your own", i.said)
        self.assertEqual((await w.db.get_trade(1))["status"], "OPEN")
        i = await w.press(post, "Delete", self.accepter)
        self.assertIn("Only the poster", i.said)

        i = await w.press(post, "Accept", self.accepter)
        self.assertIn("Ticket created", i.said)
        made = w.guild.created[-1]
        ticket_channel = made.channel
        overwrites = made.overwrites
        self.assertEqual(
            set(overwrites),
            {w.guild.default_role, self.poster, self.accepter, w.guild.staff_role, w.guild.me},
            "the ticket must be visible to exactly the poster, accepter, staff and the bot",
        )
        self.assertIs(overwrites[w.guild.default_role].view_channel, False)
        self.assertIs(made.category, w.category)
        ticket_msg = ticket_channel.messages[0]
        self.assertIn(f"<@{POSTER}>", ticket_msg.content)
        self.assertIn(f"<@{ACCEPTER}>", ticket_msg.content)
        self.assertEqual(
            sorted(u.id for u in ticket_msg.allowed_mentions.users), [POSTER, ACCEPTER]
        )
        self.assertEqual(
            ticket_msg.labels, ["Vouch", "Cancel Trade", "Call Staff", "Close Ticket", "Resolve"]
        )
        self.assertEqual(post.custom_ids, [], "an accepted post loses its buttons")
        self.assertIn("🟡 In a ticket", post.embed.description)

        await w.restart()  # ticket buttons must still work

        # Vouching: only the two traders, only once, only in the ticket.
        i = await w.press(ticket_msg, "Vouch", self.outsider)
        self.assertIn("Only the two traders and staff", i.said)
        i = await w.press(ticket_msg, "Vouch", self.staff)
        self.assertIn("Only the two traders can vouch", i.said)
        i = await self.vouch(ticket_msg, self.accepter, "9", "nope")
        self.assertIn("rating must be a whole number from 1 to 5", i.said)
        self.assertEqual(await w.db.ticket_vouches(1), [])
        i = await self.vouch(ticket_msg, self.accepter, "5", "Smooth trade")
        self.assertIn("Vouch saved", i.said)
        self.assertIn("✅ <@102>", ticket_msg.field("Vouching"))
        self.assertIn("⏳ <@101>", ticket_msg.field("Vouching"))
        self.assertNotIn("Smooth trade", embed_text(ticket_msg.embed), "ratings stay hidden")
        i = await w.press(ticket_msg, "Vouch", self.accepter)
        self.assertIsNone(i.response.modal)
        self.assertIn("already vouched", i.said)
        self.assertEqual((await w.db.get_trade(1))["status"], "IN_TICKET")

        await w.restart()

        i = await self.vouch(ticket_msg, self.poster, "4", "Good partner")
        self.assertIn("trade is complete", i.said)
        trade = await w.db.get_trade(1)
        self.assertEqual(trade["status"], "COMPLETED")
        self.assertIsNotNone(trade["completed_at"])
        self.assertIn("✅ Completed", post.embed.description)
        self.assertEqual(post.custom_ids, [])
        self.assertEqual(
            [c["disabled"] for row in ticket_msg.payload for c in row["components"]],
            [True, True, False, False, True],
            "after completion only Call Staff and Close Ticket stay usable",
        )
        announcement = ticket_channel.messages[-1].content + "".join(
            m.content for m in ticket_channel.messages
        )
        self.assertIn("5/5", announcement)
        self.assertIn("4/5", announcement)
        transcripts = [m for m in w.log_channel.messages if m.file is not None]
        self.assertEqual(len(transcripts), 1, "one transcript in the log channel")
        text = transcripts[0].file.fp.read().decode()
        self.assertIn("Trade #1", text)
        self.assertIn("Smooth trade", text)

        # Profiles and the leaderboard count the finished trade.
        i = await self.run_command(self.outsider, "profile", member=self.poster)
        profile = i.embeds[0]
        fields = {f.name: f.value for f in profile.fields}
        self.assertEqual(fields["Vouches"], "⭐ 1")
        self.assertEqual(fields["Average rating"], "5.0 / 5")
        self.assertEqual(fields["Completed trades"], "1")
        self.assertEqual(fields["Completion rate"], "100%")
        self.assertIn("New", fields["Rank"])
        self.assertIn("Smooth trade", [f.value for f in profile.fields if "comment" in f.name][0])
        i = await self.run_command(self.outsider, "leaderboard")
        lines = i.embeds[0].description.splitlines()
        self.assertTrue(lines[0].startswith("🥇") and f"<@{POSTER}>" in lines[0], lines)
        self.assertIn(f"<@{ACCEPTER}>", lines[1])

        # Closing a finished ticket deletes the channel and leaves the trade completed.
        i = await w.press(ticket_msg, "Close Ticket", self.poster)
        i = await w.click(i.response.view, self.poster, "Yes, close", channel_id=ticket_channel.id)
        self.assertTrue(ticket_channel.deleted)
        await w.cog("Tickets").on_guild_channel_delete(ticket_channel)
        self.assertEqual((await w.db.get_trade(1))["status"], "COMPLETED")
        self.assertEqual((await w.db.get_ticket(1))["status"], "COMPLETED")
        self.assertEqual(
            len([m for m in w.log_channel.messages if m.file is not None]), 1,
            "closing must not save the transcript a second time",
        )

        self.assertEqual(mention_problems(w, self.dm_texts()), [])


    # ------------------------------------------------------------ helpers for tickets

    async def make_ticket(self, *, poster=None, accepter=None, **trade):
        """A posted trade, accepted. Returns (post, ticket channel, ticket message)."""
        poster = poster or self.poster
        accepter = accepter or self.accepter
        if not hasattr(self, "panel"):
            await self.post_panel()
        await self.world.db.clear_cooldown(GUILD_ID, poster.id, "post")
        post = await self.build_trade(poster, **trade)
        await self.world.press(post, "Accept", accepter)
        channel = self.world.guild.created[-1].channel
        return post, channel, channel.messages[0]

    async def confirm(self, interaction, user, label, channel):
        """Press the "Yes, ..." button of a confirmation (label is kept for readability)."""
        view = interaction.response.view
        self.assertIsNotNone(view, f"no confirmation shown: {interaction.said!r}")
        yes = next(c.label for c in view.children if c.label.startswith("Yes"))
        return await self.world.click(view, user, yes, channel_id=channel.id)

    # ------------------------------------------------------------ errors and restarts

    async def test_a_crash_in_a_persistent_button_still_tells_the_user(self) -> None:
        w = self.world
        post, channel, ticket_msg = await self.make_ticket()
        await w.db.clear_cooldown(GUILD_ID, POSTER, "post")
        second = await self.build_trade(self.poster, offer=("Axe", "1"), request=("Rope", "1"))
        self.expected_errors.append("Error handling interaction")
        cases = [
            (self.panel, "Create Trade", w.cog("Trades"), "start_builder", self.outsider),
            (second, "Accept", w.cog("Trades"), "accept", self.outsider),
            (second, "Delete", w.cog("Trades"), "begin_delete", self.poster),
            (ticket_msg, "Vouch", w.cog("Tickets"), "handle_button", self.poster),
        ]
        for message, button, cog, attr, user in cases:
            with self.subTest(button=button):
                with patch.object(cog, attr, AsyncMock(side_effect=RuntimeError("db is down"))):
                    i = await w.press(message, button, user)
                self.assertIn("Something went wrong", i.said)

    async def test_stopping_a_view_keeps_its_buttons_registered(self) -> None:
        # The bot calls view.stop() right after sending a post. discord.py must not take
        # the buttons' handlers away with it, or every post would die once the bot ran a while.
        w = self.world
        store = w.bot._connection._view_store
        registered = set(store._dynamic_items)
        self.assertEqual(len(registered), 4)
        post, channel, ticket_msg = await self.make_ticket()
        self.assertEqual(set(store._dynamic_items), registered)
        await w.db.clear_cooldown(GUILD_ID, POSTER, "post")
        second = await self.build_trade(self.poster, offer=("Axe", "1"), request=("Rope", "1"))
        i = await w.press(second, "Accept", self.accepter)  # a post whose view was stopped
        self.assertIn("Ticket created", i.said)

    async def test_two_people_accepting_at_once_get_one_ticket(self) -> None:
        w = self.world
        await self.post_panel()
        post = await self.build_trade(self.poster)
        w.guild.channel_creation_delay = 0.05
        first = w.press_nowait(post, "Accept", self.accepter)
        second = w.press_nowait(post, "Accept", self.outsider)
        await w.settle()
        self.assertEqual(len(w.guild.created), 1)
        said = sorted([first.said, second.said])
        self.assertIn("no longer available", said[0] + said[1])
        self.assertIn("Ticket created", said[0] + said[1])
        row = await w.db.fetchone("SELECT COUNT(*) AS n FROM tickets WHERE trade_id = 1")
        self.assertEqual(row["n"], 1)

    async def test_failed_ticket_creation_puts_the_trade_back(self) -> None:
        w = self.world
        await self.post_panel()
        post = await self.build_trade(self.poster)
        self.expected_errors.append("Could not")
        w.guild.fail_channel_creation = forbidden()
        i = await w.press(post, "Accept", self.accepter)
        self.assertNotIn("Ticket created", i.said)
        self.assertEqual((await w.db.get_trade(1))["status"], "OPEN")
        self.assertEqual(post.custom_ids, ["bread:trade:accept:1", "bread:trade:delete:1"])
        i = await w.press(post, "Accept", self.accepter)  # and it can be accepted again
        self.assertIn("Ticket created", i.said)

    async def test_accepting_between_send_and_message_id_does_not_leave_a_stale_post(self) -> None:
        w = self.world
        await self.post_panel()
        real = w.db.set_trade_message
        raced = {}

        async def accept_first(trade_id, channel_id, message_id):
            if not raced:
                raced["done"] = True
                await w.press(w.trade_channel.messages[-1], "Accept", self.accepter)
            return await real(trade_id, channel_id, message_id)

        with patch.object(w.db, "set_trade_message", accept_first):
            post = await self.build_trade(self.poster)
        self.assertEqual((await w.db.get_trade(1))["status"], "IN_TICKET")
        self.assertEqual(post.custom_ids, [], "the post must not keep an Accept button")
        self.assertIn("🟡 In a ticket", post.embed.description)

    # ------------------------------------------------------------ ticket buttons

    async def test_cancel_needs_both_traders_and_reopens_the_listing(self) -> None:
        w = self.world
        post, channel, msg = await self.make_ticket()
        i = await w.press(msg, "Cancel Trade", self.outsider)
        self.assertIn("Only the two traders and staff", i.said)
        await self.vouch(msg, self.accepter, "5", "will be thrown away")

        i = await w.press(msg, "Cancel Trade", self.poster)
        i = await self.confirm(i, self.poster, "Yes", channel)
        self.assertEqual((await w.db.get_trade(1))["status"], "IN_TICKET", "one trader is not enough")
        i = await w.press(msg, "Cancel Trade", self.poster)
        self.assertIsNone(i.response.view)
        self.assertIn("already asked to cancel", i.said)

        i = await w.press(msg, "Cancel Trade", self.accepter)
        await self.confirm(i, self.accepter, "Yes", channel)
        self.assertEqual((await w.db.get_trade(1))["status"], "OPEN")
        self.assertEqual((await w.db.get_ticket(1))["status"], "CANCELLED")
        self.assertEqual(post.custom_ids, ["bread:trade:accept:1", "bread:trade:delete:1"])
        self.assertEqual(await w.db.vouch_count(GUILD_ID, POSTER), 0, "a cancelled trade earns no vouch")
        self.assertEqual(await w.db.vouch_count(GUILD_ID, ACCEPTER), 0)

        i = await w.press(post, "Accept", self.outsider)  # relisted, so someone else can take it
        self.assertIn("Ticket created", i.said)
        self.assertEqual((await w.db.get_ticket(2))["status"], "ACTIVE")

    async def test_staff_can_cancel_resolve_call_and_close(self) -> None:
        w = self.world
        post, channel, msg = await self.make_ticket()

        i = await w.press(msg, "Call Staff", self.accepter)
        called = i.responses[0]
        self.assertIn(f"<@&{50}>", called.content)
        self.assertEqual([r.id for r in called.allowed_mentions.roles], [50])
        self.assertIs(called.allowed_mentions.users, False)
        self.assertIs(called.allowed_mentions.everyone, False)
        i = await w.press(msg, "Call Staff", self.poster)
        self.assertIn("already called", i.said.lower())
        i = await w.press(msg, "Call Staff", self.outsider)
        self.assertIn("Only the two traders and staff", i.said)

        i = await w.press(msg, "Close Ticket", self.poster)
        self.assertIn("staff", i.said.lower(), "traders cannot close a live ticket")
        i = await w.press(msg, "Resolve", self.poster)
        self.assertIn("staff", i.said.lower())

        await self.vouch(msg, self.accepter, "5", "ok")
        i = await w.press(msg, "Resolve", self.staff)
        await self.confirm(i, self.staff, "Yes", channel)
        self.assertEqual((await w.db.get_trade(1))["status"], "COMPLETED")
        self.assertIn("✅ Completed", post.embed.description)

    async def test_staff_closing_a_live_ticket_reopens_the_trade_and_saves_a_transcript(self) -> None:
        w = self.world
        post, channel, msg = await self.make_ticket()
        i = await w.press(msg, "Close Ticket", self.staff)
        await self.confirm(i, self.staff, "Yes", channel)
        self.assertTrue(channel.deleted)
        self.assertEqual((await w.db.get_trade(1))["status"], "OPEN")
        self.assertEqual(len([m for m in w.log_channel.messages if m.file]), 1)
        self.assertEqual(post.custom_ids, ["bread:trade:accept:1", "bread:trade:delete:1"])

    async def test_a_deleted_channel_or_a_leaving_trader_is_cleaned_up(self) -> None:
        w = self.world
        # the ticket channel is deleted by hand
        post, channel, msg = await self.make_ticket()
        channel.deleted = True
        w.channels.pop(channel.id)
        w.bot.dispatch("guild_channel_delete", channel)
        await w.settle()
        self.assertEqual((await w.db.get_trade(1))["status"], "OPEN")
        self.assertEqual((await w.db.get_ticket(1))["status"], "CANCELLED")

        # the accepter leaves mid-ticket: listing reopens
        i = await w.press(post, "Accept", self.accepter)
        channel2 = w.guild.created[-1].channel
        del w.guild.members[ACCEPTER]
        w.bot.dispatch("member_remove", self.accepter)
        await w.settle()
        self.assertEqual((await w.db.get_trade(1))["status"], "OPEN")
        self.assertEqual(post.custom_ids, ["bread:trade:accept:1", "bread:trade:delete:1"])

        # the poster leaves with an open listing: it disappears
        del w.guild.members[POSTER]
        w.bot.dispatch("member_remove", self.poster)
        await w.settle()
        self.assertEqual((await w.db.get_trade(1))["status"], "DELETED")
        self.assertNotIn(post, w.trade_channel.messages)

    # ------------------------------------------------------------ rules and limits

    async def test_listing_rules_cooldown_limit_and_bans(self) -> None:
        w = self.world
        await self.post_panel()
        await self.build_trade(self.poster)
        i = await w.press(self.panel, "Create Trade", self.poster)
        self.assertIn("wait", i.said.lower())
        for n in range(4):
            await w.db.clear_cooldown(GUILD_ID, POSTER, "post")
            await self.build_trade(self.poster, offer=(f"Item {n}", "1"))
        await w.db.clear_cooldown(GUILD_ID, POSTER, "post")
        i = await w.press(self.panel, "Create Trade", self.poster)
        self.assertIn("5", i.said)
        self.assertIsNone(i.response.view, "no builder past the listing limit")

        i = await self.run_command(self.outsider, "tradeban", user=self.eve, reason="x")
        self.assertIn("permission", i.said.lower())
        await self.build_trade(self.eve)
        eve_post = w.trade_channel.messages[-1]
        await self.run_command(self.staff, "tradeban", user=self.eve, reason="scam")
        self.assertNotIn(eve_post, w.trade_channel.messages, "a banned user's listings are removed")
        i = await w.press(self.panel, "Create Trade", self.eve)
        self.assertIn("banned", i.said.lower())
        first = w.trade_channel.messages[1]
        i = await w.press(first, "Accept", self.eve)
        self.assertIn("banned", i.said.lower())
        await self.run_command(self.staff, "tradeunban", user=self.eve)
        await w.db.clear_cooldown(GUILD_ID, EVE, "post")
        i = await w.press(self.panel, "Create Trade", self.eve)
        self.assertIsNotNone(i.response.view)

    async def test_expiry_sweep_closes_old_listings_but_not_live_tickets(self) -> None:
        w = self.world
        post, channel, msg = await self.make_ticket()
        await w.db.clear_cooldown(GUILD_ID, POSTER, "post")
        old = await self.build_trade(self.poster, offer=("Old", "1"))
        await w.db.execute("UPDATE trades SET expires_at = 1")
        i = await w.press(old, "Accept", self.outsider)
        self.assertIn("expired", i.said.lower())
        await w.cog("Extras").sweep_expired()
        self.assertEqual((await w.db.get_trade(2))["status"], "EXPIRED")
        self.assertEqual(old.custom_ids, [])
        self.assertEqual((await w.db.get_trade(1))["status"], "IN_TICKET")

    async def test_slow_work_is_acknowledged_first(self) -> None:
        w = self.world
        w.guild.channel_creation_delay = 0.05
        events = w.events
        start = len(events)
        await self.post_panel()
        self.assertLess(events.index("defer", start), events.index("send:trade-panel", start))
        post = await self.build_trade(self.poster)
        mark = len(events)
        await w.press(post, "Accept", self.accepter)
        self.assertLess(events.index("defer", mark), events.index("create_channel", mark))

    def attachment(self, text: str, name: str = "items.txt"):
        data = text.encode()

        async def read() -> bytes:
            self.world.events.append("download")
            return data

        from types import SimpleNamespace

        return SimpleNamespace(filename=name, size=len(data), read=read)

    # ------------------------------------------------------------ admin and the builder

    async def test_catalog_admin_commands_and_the_dropdown_builder(self) -> None:
        w = self.world
        text = "Weapons > Assault > M4A1\nWeapons > SMG > MP5\nWeapons > SMG > MP5\nnope\nA>B>C>D\n"
        mark = len(w.events)
        i = await self.run_command(self.staff, "item", "import", file=self.attachment(text))
        self.assertLess(w.events.index("defer", mark), w.events.index("download", mark))
        self.assertIn("2", i.said)
        i = await self.run_command(self.outsider, "item", "import", file=self.attachment(text))
        self.assertIn("permission", i.said.lower())
        i = await self.run_command(self.staff, "item", "import", file=self.attachment("x", "a.png"))
        self.assertIn(".txt", i.said)

        i = await self.run_command(self.staff, "item", "add", category="Tools", subcategory="Hand", item="Hammer")
        self.assertIn("Added", i.said)
        i = await self.run_command(self.staff, "item", "add", category="Tools", subcategory="Hand", item="hammer")
        self.assertIn("already", i.said.lower())
        i = await self.run_command(self.staff, "item", "rename", category="Tools", subcategory="Hand",
                                   item="Hammer", new_name="Mallet")
        self.assertIn("Mallet", i.said)
        i = await self.run_command(self.staff, "item", "list")
        self.assertIn("Weapons", i.embeds[0].description)

        from cogs import admin as admin_module

        self.assertEqual(await admin_module.category_suggestions(self.world.interaction(self.outsider), ""), [])
        self.assertTrue(await admin_module.category_suggestions(self.world.interaction(self.staff), ""))

        # Remove with a confirmation that only the staff member who asked can use.
        i = await self.run_command(self.staff, "item", "remove", category="Tools")
        other = self.world.add_member(107, staff=True)
        denied = await w.click(i.response.view, other, "Remove")
        self.assertIn("permission", denied.said.lower())
        await w.click(i.response.view, self.staff, "Remove")
        self.assertIsNone(await w.db.catalog_find(GUILD_ID, ["Tools"]))

        # Build a trade by picking from the dropdowns.
        await self.post_panel()
        weapons = (await w.db.catalog_find(GUILD_ID, ["Weapons"]))["id"]
        assault = (await w.db.catalog_find(GUILD_ID, ["Weapons", "Assault"]))["id"]
        m4 = (await w.db.catalog_find(GUILD_ID, ["Weapons", "Assault", "M4A1"]))["id"]
        i = await w.press(self.panel, "Create Trade", self.poster)
        builder = i.response.view
        await w.choose(builder, self.poster, "Category", weapons)
        await w.choose(builder, self.poster, "Subcategory", assault)
        i = await w.choose(builder, self.poster, "Item", m4)
        modal = i.response.modal
        done = await w.submit(modal, self.poster, Quantity="1,000")
        self.assertIn("1,000× M4A1", done.embeds[0].description)

    async def test_dropdowns_page_through_more_than_25_entries(self) -> None:
        w = self.world
        await w.db.catalog_add_paths(GUILD_ID, [(f"Cat {n:02d}", "Sub", "Item") for n in range(30)])
        await self.post_panel()
        i = await w.press(self.panel, "Create Trade", self.poster)
        builder = i.response.view
        seen = set()
        for _ in range(4):
            select = next(c for c in builder.children if getattr(c, "placeholder", "") == "Category")
            self.assertLessEqual(len(select.options), 25)
            seen |= {o.label for o in select.options if o.value != "more"}
            await w.choose(builder, self.poster, "Category", "more")
        self.assertEqual(seen, {f"Cat {n:02d}" for n in range(30)})

    # ------------------------------------------------------------ search, profile, reports

    async def test_search_mytrades_report_wishlist_and_stats(self) -> None:
        w = self.world
        await self.post_panel()
        post = await self.build_trade(self.poster)
        i = await self.run_command(self.outsider, "search", item="gold bar")
        self.assertIn("#1", i.embeds[0].description)
        i = await self.run_command(self.outsider, "search", item="unobtainium")
        self.assertIn("No open trades", i.said + "".join(e.description or "" for e in i.embeds))
        i = await self.run_command(self.poster, "mytrades")
        self.assertIn("#1", i.embeds[0].description)
        i = await self.run_command(self.outsider, "report", member=self.poster, reason="x @everyone")
        self.assertIn("sent", i.said.lower())
        self.assertTrue(any(m.embeds for m in w.log_channel.messages))
        await self.run_command(self.dave, "wishlist", "add", item="Sword")
        i = await self.run_command(self.dave, "wishlist", "list")
        self.assertIn("Sword", i.said + "".join(e.description or "" for e in i.embeds))
        await self.run_command(self.dave, "wishlist", "remove", item="Sword")
        i = await self.run_command(self.staff, "stats")
        self.assertTrue(i.embeds)
        i = await self.run_command(self.outsider, "stats")  # public, per SPEC.md
        self.assertTrue(i.embeds)

    # ------------------------------------------------------------ Discord limits

    async def add_manual(self, builder, user, name: str, quantity: str) -> None:
        labels = [getattr(c, "label", None) for c in builder.children]
        if "Type manually" not in labels:
            await self.world.click(builder, user, "Add another item")
        modal = (await self.world.click(builder, user, "Type manually")).response.modal
        await self.world.submit(modal, user, Item_name=name, Quantity=quantity)

    async def test_worst_case_embeds_and_messages_fit_discord_limits(self) -> None:
        w = self.world
        await self.post_panel()
        nasty = "*_~`|>" * 16  # every character gets a backslash added when escaped
        i = await w.press(self.panel, "Create Trade", self.poster)
        builder = i.response.view
        for side in ("OFFER", "REQUEST"):
            for n in range(10):  # the maximum per side
                await self.add_manual(builder, self.poster, (f"{n}" + nasty)[:100], "1,000,000")
            await w.click(builder, self.poster, "Next")
        self.assertEqual({k: len(v) for k, v in builder.items.items()}, {"OFFER": 10, "REQUEST": 10})
        modal = (await w.click(builder, self.poster, "Add note")).response.modal
        await w.submit(modal, self.poster, **{"Note_(optional)": (nasty * 4)[:300]})
        done = await w.click(builder, self.poster, "Post")
        await w.settle()
        self.assertIn("live", done.said.lower() + "".join(r.content or "" for r in done.responses))
        post = w.trade_channel.messages[-1]
        await w.press(post, "Accept", self.accepter)
        ticket_msg = w.guild.created[-1].channel.messages[0]
        await self.vouch(ticket_msg, self.accepter, "5", (nasty * 4)[:300])
        await self.vouch(ticket_msg, self.poster, "5", (nasty * 4)[:300])
        for message in w.sent:
            for embed in message.embeds:
                self.assertLessEqual(len(embed), 6000, embed.title)
                for field in embed.fields:
                    self.assertLessEqual(len(field.value), 1024, field.name)
                    self.assertLessEqual(len(field.name), 256)
            self.assertLessEqual(len(message.content), 2000)
        for r in done.responses:
            for embed in ([r.embed] if r.embed else []):
                self.assertLessEqual(len(embed), 6000)
        self.assertEqual(mention_problems(w, self.dm_texts()), [])

    async def test_text_typed_by_users_never_pings(self) -> None:
        w = self.world
        evil = "@everyone @here <@123456789012345678> <@&123456789012345678>"
        post, channel, msg = await self.make_ticket(offer=(evil[:60], "1"), note=evil)
        await self.vouch(msg, self.accepter, "5", evil)
        await self.vouch(msg, self.poster, "5", evil)
        await self.run_command(self.outsider, "report", member=self.poster, reason=evil)
        await self.run_command(self.staff, "tradeban", user=self.eve, reason=evil)
        await self.run_command(self.dave, "wishlist", "add", item=evil[:60])
        await self.run_command(self.outsider, "profile", member=self.poster)
        self.assertEqual(mention_problems(w, self.dm_texts()), [])
        texts = "\n".join(m.content + "".join(embed_text(e) for e in m.embeds) for m in w.sent)
        self.assertIn("@\u200beveryone", texts, "escaping really happened, the check isn't vacuous")


    # ------------------------------------------------------------ permissions and schema

    async def test_every_staff_command_refuses_a_normal_member(self) -> None:
        w = self.world
        await w.db.catalog_add_paths(GUILD_ID, [("Tools", "Hand", "Hammer")])
        attempts = [
            (("item", "add"), dict(category="Tools", subcategory="Hand", item="Saw")),
            (("item", "rename"), dict(category="Tools", subcategory="Hand", item="Hammer", new_name="X")),
            (("item", "remove"), dict(category="Tools")),
            (("item", "list"), {}),
            (("item", "import"), dict(file=self.attachment("A > B > C"))),
            (("setup", "panel"), {}),
            (("setup", "banner"), dict(url="https://example.com/x.png")),
            (("tradeban",), dict(user=self.eve, reason="x")),
            (("tradeunban",), dict(user=self.eve)),
        ]
        for path, kwargs in attempts:
            with self.subTest(command=" ".join(path)):
                i = await self.run_command(self.outsider, *path, **kwargs)
                self.assertIn("permission", i.said.lower())
                self.assertEqual(i.response.modal, None)
        self.assertEqual(w.trade_channel.messages, [], "no panel was posted")
        self.assertIsNotNone(await w.db.catalog_find(GUILD_ID, ["Tools", "Hand", "Hammer"]))
        self.assertFalse(await w.db.is_banned(GUILD_ID, EVE))
        self.assertIsNone(await w.db.get_setting(GUILD_ID, "banner_url"))

    async def test_commands_refuse_to_run_outside_the_server(self) -> None:
        for path, kwargs in [(("profile",), {}), (("leaderboard",), {}), (("mytrades",), {})]:
            with self.subTest(command=path[0]):
                i = await self.world.invoke(
                    self.command(*path), self.outsider, guild_id=None, **kwargs
                )
                self.assertEqual(i.embeds, [])

    async def test_database_has_the_tables_the_spec_names(self) -> None:
        rows = await self.world.db.fetchall("SELECT name FROM sqlite_master WHERE type = 'table'")
        have = {r["name"] for r in rows}
        spec = {"catalog", "trades", "trade_items", "tickets", "vouches", "wishlists", "bans",
                "settings", "cooldowns"}
        self.assertTrue(spec <= have, f"missing tables: {spec - have}")


if __name__ == "__main__":
    unittest.main()
