"""/search, /mytrades, /wishlist and its DMs, /report, trade bans, /stats and expiry."""

import asyncio
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from cogs.extras import MAX_WISHLIST, Extras
from cogs.trades import Trades
from database import Database, PostRefused, like_pattern
from tests.support import (
    ACCEPTER,
    GUILD_ID,
    LOG_CHANNEL_ID,
    OUTSIDER,
    POSTER,
    STAFF,
    FakeBot,
    FakeInteraction,
    make_trade_and_ticket,
    make_user,
    post_trade,
    seed_completed,
    seed_trade,
)


def forbidden() -> discord.Forbidden:
    return discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Cannot send messages")


class ExtrasCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "bot.db"
        await self.start()
        self.addAsyncCleanup(self.stop)

    async def start(self) -> None:
        self.db = Database(self.path)
        await self.db.connect()
        self.bot = FakeBot(self.db)
        self.cog = Extras(self.bot)  # not added to a bot, so the expiry loop is not running
        self.bot.cogs["Extras"] = self.cog

    async def stop(self) -> None:
        await self.db.close()

    def ix(self, user_id: int = POSTER, *, staff: bool = False, admin: bool = False) -> FakeInteraction:
        user = make_user(user_id, staff=staff, admin=admin)
        self.bot.guild.add_member(user)
        return FakeInteraction(self.bot, user, 1)

    @staticmethod
    def field(embed, name: str) -> str:
        return next(f.value for f in embed.fields if f.name == name)

    async def click(self, view, button: str, user_id: int = POSTER) -> FakeInteraction:
        interaction = self.ix(user_id)
        await getattr(view, button).callback(interaction)
        return interaction


class LikeTest(unittest.TestCase):
    def test_wildcards_are_taken_literally(self) -> None:
        self.assertEqual(like_pattern("a%b_c\\d"), "%a\\%b\\_c\\\\d%")


class SearchTest(ExtrasCase):
    async def test_finds_offers_and_requests_ignoring_case(self) -> None:
        offers = await post_trade(self.db, POSTER, offer=[("M4A1", 2)], request=[("Gold", 5)])
        wants = await post_trade(self.db, ACCEPTER, offer=[("Bread", 1)], request=[("m4a1 silver", 1)])
        other = await post_trade(self.db, OUTSIDER, offer=[("Apple", 1)], request=[("Pear", 1)])

        i = self.ix()
        await self.cog.run_search(i, "M4a1")
        text = i.embeds[-1].description
        self.assertIn(f"**#{offers}**", text)
        self.assertIn(f"**#{wants}**", text)
        self.assertNotIn(f"**#{other}**", text)
        self.assertIn("offers it", text)
        self.assertIn("wants it", text)
        self.assertIn("[jump](https://discord.com/channels/1/8000/", text)
        self.assertTrue(i.response.ephemeral)

    async def test_no_results(self) -> None:
        await post_trade(self.db, POSTER)
        i = self.ix()
        await self.cog.run_search(i, "unobtainium")
        self.assertIn("No open trades", i.embeds[-1].description)
        self.assertIsNone(i.response.view)

    async def test_search_term_rules(self) -> None:
        i = self.ix()
        await self.cog.run_search(i, "a")
        self.assertIn("at least 2 characters", i.said)
        i = self.ix()
        await self.cog.run_search(i, "   ")
        self.assertIn("can't be empty", i.said)
        self.assertEqual(i.embeds, [])

    async def test_percent_and_underscore_match_literally(self) -> None:
        await post_trade(self.db, POSTER, offer=[("Gold", 1)])
        await post_trade(self.db, POSTER, offer=[("100% Wool", 1)])
        for term, found in (("%%", False), ("g_ld", False), ("100%", True), ("Gold", True)):
            i = self.ix()
            await self.cog.run_search(i, term)
            self.assertEqual("**#" in i.embeds[-1].description, found, term)

    async def test_only_live_open_listings_are_listed(self) -> None:
        live = await post_trade(self.db, POSTER, offer=[("Sword", 1)])
        expired_unswept = await post_trade(self.db, POSTER, offer=[("Sword", 1)], lifetime=-10)
        in_ticket = await post_trade(self.db, POSTER, offer=[("Sword", 1)])
        deleted = await post_trade(self.db, POSTER, offer=[("Sword", 1)])
        done = await post_trade(self.db, POSTER, offer=[("Sword", 1)])
        for trade_id, status in ((in_ticket, "IN_TICKET"), (deleted, "DELETED"), (done, "COMPLETED")):
            await self.db.execute("UPDATE trades SET status = ? WHERE id = ?", (status, trade_id))

        i = self.ix()
        await self.cog.run_search(i, "sword")
        text = i.embeds[-1].description
        self.assertIn(f"**#{live}**", text)
        for gone in (expired_unswept, in_ticket, deleted, done):
            self.assertNotIn(f"**#{gone}**", text)

    async def test_pagination(self) -> None:
        ids = [await post_trade(self.db, POSTER, offer=[("Sword", n + 1)]) for n in range(12)]
        i = self.ix()
        await self.cog.run_search(i, "sword")
        view = i.response.view
        self.assertEqual(i.embeds[-1].footer.text, "Page 1/3 · 12 trades")
        # Newest first: the last five posted.
        for trade_id in ids[:6:-1]:
            self.assertIn(f"**#{trade_id}**", i.embeds[-1].description)
        self.assertNotIn(f"**#{ids[0]}**", i.embeds[-1].description)

        page2 = await self.click(view, "next")
        page3 = await self.click(view, "next")
        self.assertEqual(page3.embeds[-1].footer.text, "Page 3/3 · 12 trades")
        self.assertEqual(page3.embeds[-1].description.count("**#"), 2)
        self.assertIn(f"**#{ids[0]}**", page3.embeds[-1].description)
        self.assertTrue(view.next.disabled)
        self.assertEqual(page2.embeds[-1].description.count("**#"), 5)

    async def test_long_item_lists_stay_short(self) -> None:
        offer = [(f"Item number {n} " + "x" * 80, n + 1) for n in range(10)]
        await post_trade(self.db, POSTER, offer=offer[:10], request=[("Gold", 1)])
        i = self.ix()
        await self.cog.run_search(i, "item number")
        text = i.embeds[-1].description
        self.assertIn("(+7 more)", text)
        self.assertLess(len(text), 1000)


class MyTradesTest(ExtrasCase):
    async def test_a_user_with_no_trades(self) -> None:
        i = self.ix(4242)
        await self.cog.show_mytrades(i)
        self.assertIn("no trades yet", i.embeds[-1].description)
        self.assertIsNone(i.response.view)

    async def test_lists_posted_and_accepted_trades_only(self) -> None:
        mine = await post_trade(self.db, POSTER)
        accepted_trade = await post_trade(self.db, ACCEPTER)
        await self.db.open_ticket(accepted_trade, POSTER)
        deleted = await post_trade(self.db, POSTER)
        await self.db.execute("UPDATE trades SET status = 'DELETED' WHERE id = ?", (deleted,))
        not_mine = await post_trade(self.db, OUTSIDER)
        # A trade POSTER accepted, but the ticket was cancelled: no longer theirs.
        dropped = await post_trade(self.db, ACCEPTER)
        dropped_ticket = await self.db.open_ticket(dropped, POSTER)
        await self.db.cancel_ticket(dropped_ticket, reopen=True)

        i = self.ix(POSTER)
        await self.cog.show_mytrades(i)
        text = i.embeds[-1].description
        self.assertIn(f"**#{mine}**", text)
        self.assertIn(f"**#{accepted_trade}**", text)
        self.assertIn("you accepted it", text)
        self.assertIn("you posted it", text)
        for absent in (deleted, not_mine, dropped):
            self.assertNotIn(f"**#{absent}**", text)
        self.assertTrue(i.response.ephemeral)

    async def test_live_trades_come_before_finished_ones_and_pages_work(self) -> None:
        old_open = await post_trade(self.db, POSTER)
        finished = [await post_trade(self.db, POSTER) for _ in range(6)]
        for trade_id in finished:
            await self.db.execute("UPDATE trades SET status = 'EXPIRED' WHERE id = ?", (trade_id,))
        i = self.ix(POSTER)
        await self.cog.show_mytrades(i)
        self.assertTrue(i.embeds[-1].description.startswith(f"**#{old_open}**"))  # live first
        self.assertEqual(i.embeds[-1].footer.text, "Page 1/2 · 7 trades")
        page2 = await self.click(i.response.view, "next")
        self.assertEqual(page2.embeds[-1].description.count("**#"), 2)

    async def test_other_users_see_only_their_own(self) -> None:
        await post_trade(self.db, POSTER)
        i = self.ix(OUTSIDER)
        await self.cog.show_mytrades(i)
        self.assertIn("no trades yet", i.embeds[-1].description)


class WishlistCommandsTest(ExtrasCase):
    async def test_add_list_remove(self) -> None:
        i = self.ix()
        await self.cog.wishlist_add.callback(self.cog, i, "  M4A1 ")
        self.assertIn("Added **M4A1**", i.said)
        i = self.ix()
        await self.cog.wishlist_add.callback(self.cog, i, "m4a1")  # same item, other case
        self.assertIn("already on your wishlist", i.said)
        i = self.ix()
        await self.cog.wishlist_add.callback(self.cog, i, "Gold")
        i = self.ix()
        await self.cog.wishlist_list.callback(self.cog, i)
        self.assertEqual(i.embeds[-1].description, "• Gold\n• M4A1")
        self.assertEqual(i.embeds[-1].footer.text, f"2/{MAX_WISHLIST} items")
        i = self.ix()
        await self.cog.wishlist_remove.callback(self.cog, i, "GOLD")
        self.assertIn("Removed **GOLD**", i.said)
        i = self.ix()
        await self.cog.wishlist_remove.callback(self.cog, i, "Gold")
        self.assertIn("isn't on your wishlist", i.said)

    async def test_empty_list(self) -> None:
        i = self.ix(4242)
        await self.cog.wishlist_list.callback(self.cog, i)
        self.assertIn("wishlist is empty", i.said)

    async def test_the_list_has_a_limit_and_is_per_user(self) -> None:
        for n in range(MAX_WISHLIST):
            i = self.ix()
            await self.cog.wishlist_add.callback(self.cog, i, f"Item {n}")
        i = self.ix()
        await self.cog.wishlist_add.callback(self.cog, i, "One too many")
        self.assertIn("wishlist is full", i.said)
        other = self.ix(ACCEPTER)
        await self.cog.wishlist_add.callback(self.cog, other, "One too many")
        self.assertIn("Added", other.said)

    async def test_simultaneous_adds_cannot_exceed_the_limit(self) -> None:
        outcomes = await asyncio.gather(
            *(self.db.wishlist_add(GUILD_ID, POSTER, f"Item {n}", 5) for n in range(20))
        )
        self.assertEqual(outcomes.count("added"), 5)
        self.assertEqual(len(await self.db.wishlist_list(GUILD_ID, POSTER)), 5)

    async def test_names_are_shown_without_pings_or_markdown_tricks(self) -> None:
        i = self.ix()
        await self.cog.wishlist_add.callback(self.cog, i, "@everyone **bold**")
        self.assertNotIn("@everyone", i.said)


class WishlistDmTest(ExtrasCase):
    """The DMs sent when a trade is posted."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        patcher = patch("cogs.extras.WISHLIST_DM_DELAY_SECONDS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.users: dict[int, MagicMock] = {}

    def member(self, user_id: int, wants: list[str] | None = None, **kwargs) -> MagicMock:
        user = make_user(user_id, **kwargs)
        self.bot.guild.add_member(user)
        self.users[user_id] = user
        return user

    async def wish(self, user_id: int, *names: str) -> None:
        for name in names:
            await self.db.wishlist_add(GUILD_ID, user_id, name, MAX_WISHLIST)

    async def test_everyone_with_a_matching_wish_is_told_once(self) -> None:
        a, b = self.member(11), self.member(12)
        await self.wish(11, "m4a1", "Armor")  # matches two items in one trade: one DM
        await self.wish(12, "M4A1")
        trade_id = await post_trade(self.db, POSTER, offer=[("M4A1", 1), ("Armor", 1)])

        self.assertEqual(await self.cog.notify_wishlists(trade_id), 2)
        a.send.assert_awaited_once()
        b.send.assert_awaited_once()
        text = a.send.await_args.args[0]
        self.assertIn("**M4A1**", text)
        self.assertIn("**Armor**", text)
        self.assertIn(f"https://discord.com/channels/1/8000/{9000 + trade_id}", text)
        self.assertIn("embed", a.send.await_args.kwargs)
        self.assertEqual(
            a.send.await_args.kwargs["allowed_mentions"].to_dict(),
            discord.AllowedMentions.none().to_dict(),
        )

    async def test_someone_with_dms_closed_is_skipped_and_the_rest_still_get_theirs(self) -> None:
        closed = self.member(11)
        closed.send.side_effect = forbidden()
        before, after = self.member(10), self.member(12)
        for uid in (10, 11, 12):
            await self.wish(uid, "Sword")
        trade_id = await post_trade(self.db, POSTER, offer=[("Sword", 1)])

        delivered = await self.cog.notify_wishlists(trade_id)
        self.assertEqual(delivered, 2)
        closed.send.assert_awaited_once()  # it was tried
        before.send.assert_awaited_once()
        after.send.assert_awaited_once()  # and the failure didn't stop the next person

    async def test_everyone_with_dms_closed(self) -> None:
        for uid in (11, 12):
            self.member(uid).send.side_effect = forbidden()
            await self.wish(uid, "Sword")
        trade_id = await post_trade(self.db, POSTER, offer=[("Sword", 1)])
        self.assertEqual(await self.cog.notify_wishlists(trade_id), 0)

    async def test_other_discord_errors_are_survived_too(self) -> None:
        broken = self.member(11)
        broken.send.side_effect = discord.HTTPException(MagicMock(status=500, reason="boom"), "boom")
        fine = self.member(12)
        await self.wish(11, "Sword")
        await self.wish(12, "Sword")
        trade_id = await post_trade(self.db, POSTER, offer=[("Sword", 1)])
        self.assertEqual(await self.cog.notify_wishlists(trade_id), 1)
        fine.send.assert_awaited_once()

    async def test_nobody_else_is_messaged(self) -> None:
        poster = self.member(POSTER)
        left = make_user(13)  # on a wishlist but no longer in the server
        banned = self.member(14)
        wants_it = self.member(15)  # wants the item the trade *requests*, not offers
        bystander = self.member(16)
        await self.wish(POSTER, "Sword")  # the poster's own wish
        await self.wish(13, "Sword")
        await self.wish(14, "Sword")
        await self.wish(15, "Gold")
        await self.db.ban_user(GUILD_ID, 14, STAFF, "scammer")
        trade_id = await post_trade(self.db, POSTER, offer=[("Sword", 1)], request=[("Gold", 1)])

        self.assertEqual(await self.cog.notify_wishlists(trade_id), 0)
        for user in (poster, left, banned, wants_it, bystander):
            user.send.assert_not_awaited()

    async def test_nothing_is_sent_for_a_trade_that_is_no_longer_open(self) -> None:
        user = self.member(11)
        await self.wish(11, "Sword")
        trade_id = await post_trade(self.db, POSTER, offer=[("Sword", 1)])
        await self.db.execute("UPDATE trades SET status = 'DELETED' WHERE id = ?", (trade_id,))
        self.assertEqual(await self.cog.notify_wishlists(trade_id), 0)
        user.send.assert_not_awaited()

    async def test_sending_stops_if_the_trade_is_taken_midway(self) -> None:
        first, second = self.member(11), self.member(12)
        await self.wish(11, "Sword")
        await self.wish(12, "Sword")
        trade_id = await post_trade(self.db, POSTER, offer=[("Sword", 1)])

        async def taken(*_args, **_kwargs):
            await self.db.execute("UPDATE trades SET status = 'IN_TICKET' WHERE id = ?", (trade_id,))

        first.send.side_effect = taken
        self.assertEqual(await self.cog.notify_wishlists(trade_id), 1)
        second.send.assert_not_awaited()

    async def test_the_event_handler_never_raises(self) -> None:
        self.member(11)
        await self.wish(11, "Sword")
        trade_id = await post_trade(self.db, POSTER, offer=[("Sword", 1)])
        self.bot.trades.trade_embed.side_effect = RuntimeError("boom")
        await self.cog.on_trade_posted(trade_id)  # must not propagate
        await self.cog.on_trade_posted(999999)  # a trade that doesn't exist

    async def test_no_wishes_means_no_work(self) -> None:
        trade_id = await post_trade(self.db, POSTER, offer=[("Sword", 1)])
        self.assertEqual(await self.cog.notify_wishlists(trade_id), 0)
        self.bot.trades.trade_embed.assert_not_awaited()


class ReportTest(ExtrasCase):
    async def test_the_report_reaches_the_log_channel(self) -> None:
        target = make_user(ACCEPTER)
        i = self.ix(POSTER)
        await self.cog.send_report(i, target, "  scammed me\n @everyone ")
        self.assertIn("report was sent", i.said)
        call = self.bot.log_channel.send.await_args
        embed = call.kwargs["embed"]
        self.assertEqual(self.field(embed, "Reporter"), f"<@{POSTER}> ({POSTER})")
        self.assertEqual(self.field(embed, "Reported"), f"<@{ACCEPTER}> ({ACCEPTER})")
        self.assertNotIn("@everyone", self.field(embed, "Reason"))
        self.assertIn("scammed me", self.field(embed, "Reason"))
        self.assertEqual(
            call.kwargs["allowed_mentions"].to_dict(), discord.AllowedMentions.none().to_dict()
        )

    async def test_a_second_report_straight_away_has_to_wait(self) -> None:
        await self.cog.send_report(self.ix(POSTER), make_user(ACCEPTER), "first")
        i = self.ix(POSTER)
        await self.cog.send_report(i, make_user(OUTSIDER), "second")
        self.assertIn("Please wait", i.said)
        self.assertEqual(self.bot.log_channel.send.await_count, 1)
        # Someone else isn't held up by that cooldown.
        other = self.ix(ACCEPTER)
        await self.cog.send_report(other, make_user(OUTSIDER), "third")
        self.assertEqual(self.bot.log_channel.send.await_count, 2)

    async def test_cannot_report_yourself_or_a_bot_or_with_no_reason(self) -> None:
        i = self.ix(POSTER)
        await self.cog.send_report(i, make_user(POSTER), "me")
        self.assertIn("can't report yourself", i.said)
        i = self.ix(POSTER)
        await self.cog.send_report(i, make_user(999, bot=True), "bot")
        self.assertIn("Bots can't be reported", i.said)
        i = self.ix(POSTER)
        await self.cog.send_report(i, make_user(ACCEPTER), " \n ")
        self.assertIn("say what happened", i.said)
        i = self.ix(POSTER)
        await self.cog.send_report(i, make_user(ACCEPTER), "x" * 501)
        self.assertIn("at most 500", i.said)
        self.bot.log_channel.send.assert_not_awaited()

    async def test_no_log_channel_does_not_use_up_the_cooldown(self) -> None:
        del self.bot.channels[LOG_CHANNEL_ID]
        i = self.ix(POSTER)
        await self.cog.send_report(i, make_user(ACCEPTER), "help")
        self.assertIn("can't reach staff", i.said)
        self.bot.add_channel(LOG_CHANNEL_ID)  # fixed
        self.bot.log_channel = self.bot.channels[LOG_CHANNEL_ID]
        i = self.ix(POSTER)
        await self.cog.send_report(i, make_user(ACCEPTER), "help")
        self.assertIn("report was sent", i.said)

    async def test_a_failed_send_lets_the_user_try_again(self) -> None:
        self.bot.log_channel.send.side_effect = forbidden()
        i = self.ix(POSTER)
        await self.cog.send_report(i, make_user(ACCEPTER), "help")
        self.assertIn("couldn't send your report", i.said)
        self.bot.log_channel.send.side_effect = None
        i = self.ix(POSTER)
        await self.cog.send_report(i, make_user(ACCEPTER), "help")
        self.assertIn("report was sent", i.said)


class BanTest(ExtrasCase):
    async def test_a_staff_ban_blocks_posting_and_removes_open_listings(self) -> None:
        target = make_user(ACCEPTER)
        self.bot.guild.add_member(target)
        first = await post_trade(self.db, ACCEPTER)
        second = await post_trade(self.db, ACCEPTER)
        bystander = await post_trade(self.db, OUTSIDER)

        i = self.ix(STAFF, staff=True)
        await self.cog.ban(i, target, "scamming")
        self.assertIn("banned from trading", i.said)
        self.assertIn("2 open listing(s)", i.said)
        self.assertTrue(await self.db.is_banned(GUILD_ID, ACCEPTER))
        for trade_id in (first, second):
            self.assertEqual((await self.db.get_trade(trade_id))["status"], "DELETED")
        self.assertEqual((await self.db.get_trade(bystander))["status"], "OPEN")
        self.assertEqual(self.bot.trades.remove_post.await_count, 2)
        logged = self.bot.log_channel.send.await_args.args[0]
        self.assertIn("trade-banned", logged)
        self.assertIn("scamming", logged)
        with self.assertRaises(PostRefused) as caught:
            await post_trade(self.db, ACCEPTER)  # create_trade refuses a banned poster
        self.assertEqual(caught.exception.reason, "banned")

    async def test_non_staff_are_refused_even_when_the_command_check_is_bypassed(self) -> None:
        i = self.ix(OUTSIDER)
        await self.cog.ban(i, make_user(ACCEPTER), "nope")
        self.assertIn("don't have permission", i.said)
        self.assertFalse(await self.db.is_banned(GUILD_ID, ACCEPTER))
        await self.db.ban_user(GUILD_ID, ACCEPTER, STAFF, "")
        i = self.ix(OUTSIDER)
        await self.cog.unban(i, make_user(ACCEPTER))
        self.assertIn("don't have permission", i.said)
        self.assertTrue(await self.db.is_banned(GUILD_ID, ACCEPTER))

    async def test_administrators_count_as_staff(self) -> None:
        i = self.ix(STAFF, admin=True)
        await self.cog.ban(i, make_user(ACCEPTER), "")
        self.assertTrue(await self.db.is_banned(GUILD_ID, ACCEPTER))

    async def test_cannot_ban_yourself_a_bot_or_other_staff(self) -> None:
        other_staff = self.ix(105, staff=True).user
        admin = self.ix(106, admin=True).user
        for target, expected in (
            (make_user(STAFF), "yourself"),
            (make_user(999, bot=True), "Bots don't trade"),
            (other_staff, "is staff"),
            (admin, "is staff"),
        ):
            i = self.ix(STAFF, staff=True)
            await self.cog.ban(i, target, "")
            self.assertIn(expected, i.said)
            self.assertFalse(await self.db.is_banned(GUILD_ID, target.id))

    async def test_banning_twice_keeps_the_first_ban(self) -> None:
        await self.cog.ban(self.ix(STAFF, staff=True), make_user(ACCEPTER), "first reason")
        i = self.ix(STAFF, staff=True)
        await self.cog.ban(i, make_user(ACCEPTER), "second reason")
        self.assertIn("already banned", i.said)
        row = await self.db.fetchone("SELECT reason FROM bans WHERE user_id = ?", (ACCEPTER,))
        self.assertEqual(row["reason"], "first reason")

    async def test_someone_who_left_the_server_can_still_be_banned(self) -> None:
        gone = make_user(777)  # never added to the guild
        i = self.ix(STAFF, staff=True)
        await self.cog.ban(i, gone, "left before we could")
        self.assertTrue(await self.db.is_banned(GUILD_ID, 777))

    async def test_staff_are_told_about_active_tickets_left_alone(self) -> None:
        trade_id, ticket_id = await make_trade_and_ticket(self.db)
        i = self.ix(STAFF, staff=True)
        await self.cog.ban(i, make_user(ACCEPTER), "")
        self.assertIn("1 active ticket(s)", i.said)
        self.assertEqual((await self.db.get_ticket(ticket_id))["status"], "ACTIVE")

    async def test_unban(self) -> None:
        await self.db.ban_user(GUILD_ID, ACCEPTER, STAFF, "")
        i = self.ix(STAFF, staff=True)
        await self.cog.unban(i, make_user(ACCEPTER))
        self.assertIn("can trade again", i.said)
        self.assertFalse(await self.db.is_banned(GUILD_ID, ACCEPTER))
        await post_trade(self.db, ACCEPTER)  # posting works again
        i = self.ix(STAFF, staff=True)
        await self.cog.unban(i, make_user(ACCEPTER))
        self.assertIn("isn't banned", i.said)

    async def test_a_banned_member_cannot_accept_a_trade(self) -> None:
        trades = Trades(self.bot)
        tickets = SimpleNamespace(start_ticket=AsyncMock())
        self.bot.cogs["Tickets"] = tickets
        trade_id = await post_trade(self.db, POSTER)
        await self.db.ban_user(GUILD_ID, ACCEPTER, STAFF, "")
        i = self.ix(ACCEPTER)
        await trades.accept(i, trade_id)
        self.assertIn("banned from trading", i.said)
        tickets.start_ticket.assert_not_awaited()


class StatsTest(ExtrasCase):
    async def test_empty_server(self) -> None:
        i = self.ix()
        await self.cog.show_stats(i)
        embed = i.embeds[-1]
        self.assertEqual(self.field(embed, "Trades posted"), "0")
        self.assertEqual(self.field(embed, "Average rating"), "—")
        self.assertEqual(self.field(embed, "Completion rate"), "—")
        self.assertEqual(self.field(embed, "Traders"), "0")

    async def test_numbers_add_up(self) -> None:
        await seed_completed(self.db, POSTER, ACCEPTER, to_accepter=5, to_poster=3)
        await seed_completed(self.db, POSTER, OUTSIDER, to_accepter=4)
        await seed_trade(self.db, ACCEPTER, OUTSIDER, trade_status="OPEN", ticket_status="CANCELLED")
        await post_trade(self.db, POSTER)  # open
        deleted = await post_trade(self.db, POSTER)
        await self.db.execute("UPDATE trades SET status = 'DELETED' WHERE id = ?", (deleted,))
        old = await post_trade(self.db, POSTER)
        await self.db.execute("UPDATE trades SET status = 'EXPIRED' WHERE id = ?", (old,))
        # A trade completed long ago: counted in the total, not in "this week".
        long_ago, _ = await seed_completed(self.db, POSTER, ACCEPTER, to_accepter=4)
        await self.db.execute("UPDATE trades SET completed_at = 1000 WHERE id = ?", (long_ago,))

        i = self.ix()
        await self.cog.show_stats(i)
        embed = i.embeds[-1]
        self.assertEqual(self.field(embed, "Trades posted"), "7")
        self.assertEqual(self.field(embed, "Open now"), "2")  # one posted, one reopened
        self.assertEqual(self.field(embed, "Completed"), "3")
        self.assertEqual(self.field(embed, "Completed this week"), "2")
        self.assertEqual(self.field(embed, "Deleted"), "1")
        self.assertEqual(self.field(embed, "Expired"), "1")
        self.assertEqual(self.field(embed, "Completion rate"), "75%")
        self.assertEqual(self.field(embed, "Traders"), "3")
        self.assertEqual(self.field(embed, "Vouches"), "⭐ 4")
        self.assertEqual(self.field(embed, "Average rating"), "4.0 / 5")


class ExpiryTest(ExtrasCase):
    async def test_listings_that_expired_while_the_bot_was_offline(self) -> None:
        stale = await post_trade(self.db, POSTER, lifetime=60)
        also_stale = await post_trade(self.db, ACCEPTER, lifetime=60)
        fresh = await post_trade(self.db, POSTER, lifetime=7 * 24 * 3600)
        busy = await post_trade(self.db, POSTER, lifetime=60)
        await self.db.open_ticket(busy, OUTSIDER)  # in a ticket: never expired
        await self.stop()  # the bot goes down...

        # ...and stays down past the stale listings' expiry.
        raw = sqlite3.connect(self.path)
        raw.execute("UPDATE trades SET expires_at = unixepoch() - 3600 WHERE id IN (?, ?, ?)",
                    (stale, also_stale, busy))
        raw.commit()
        raw.close()

        await self.start()  # ...and comes back; the sweep is the first thing it does
        self.assertEqual(await self.cog.sweep_expired(), 2)
        statuses = {t: (await self.db.get_trade(t))["status"] for t in (stale, also_stale, fresh, busy)}
        self.assertEqual(
            statuses,
            {stale: "EXPIRED", also_stale: "EXPIRED", fresh: "OPEN", busy: "IN_TICKET"},
        )
        refreshed = sorted(c.args[0] for c in self.bot.trades.refresh_post.await_args_list)
        self.assertEqual(refreshed, sorted([stale, also_stale]))
        # Nothing left to do, and nothing is touched twice.
        self.assertEqual(await self.cog.sweep_expired(), 0)
        self.assertEqual(self.bot.trades.refresh_post.await_count, 2)

    async def test_expiry_frees_the_posters_listing_slot(self) -> None:
        await post_trade(self.db, POSTER, lifetime=-5)
        self.assertEqual(await self.db.count_active_listings(GUILD_ID, POSTER), 1)
        await self.cog.sweep_expired()
        self.assertEqual(await self.db.count_active_listings(GUILD_ID, POSTER), 0)

    async def test_a_listing_is_not_expired_before_its_time(self) -> None:
        trade_id = await post_trade(self.db, POSTER, lifetime=3600)
        self.assertEqual(await self.cog.sweep_expired(), 0)
        self.assertEqual((await self.db.get_trade(trade_id))["status"], "OPEN")

    async def test_the_expiry_boundary_is_inclusive(self) -> None:
        trade_id = await post_trade(self.db, POSTER, lifetime=3600)
        expires_at = (await self.db.get_trade(trade_id))["expires_at"]
        self.assertEqual(await self.db.expire_due_trades(now=expires_at - 1), [])
        self.assertEqual(await self.db.expire_due_trades(now=expires_at), [trade_id])

    async def test_one_failing_post_update_does_not_stop_the_others(self) -> None:
        ids = [await post_trade(self.db, POSTER, lifetime=-5) for _ in range(3)]
        self.bot.trades.refresh_post.side_effect = [RuntimeError("deleted post"), True, True]
        self.assertEqual(await self.cog.sweep_expired(), 3)
        self.assertEqual(self.bot.trades.refresh_post.await_count, 3)
        for trade_id in ids:  # the database change stands even if the post couldn't be edited
            self.assertEqual((await self.db.get_trade(trade_id))["status"], "EXPIRED")

    async def test_the_background_loop_survives_a_failed_sweep(self) -> None:
        with patch.object(self.db, "expire_due_trades", side_effect=RuntimeError("disk")):
            await Extras.expiry_loop.coro(self.cog)  # must not raise, or the loop would die

    async def test_an_expired_listing_cannot_be_accepted_before_the_sweep_runs(self) -> None:
        trade_id = await post_trade(self.db, POSTER, lifetime=-5)
        self.assertIsNone(await self.db.open_ticket(trade_id, ACCEPTER))
        self.assertEqual((await self.db.get_trade(trade_id))["status"], "OPEN")

        trades = Trades(self.bot)
        tickets = SimpleNamespace(start_ticket=AsyncMock())
        self.bot.cogs["Tickets"] = tickets
        i = self.ix(ACCEPTER)
        await trades.accept(i, trade_id)
        self.assertIn("expired", i.said)
        tickets.start_ticket.assert_not_awaited()

    async def test_accepting_and_expiring_at_the_same_moment(self) -> None:
        """Whichever gets in first wins and the other changes nothing: never both."""
        for _ in range(20):
            trade_id = await post_trade(self.db, POSTER, lifetime=3600)
            far_future = 2**40  # makes the sweep see every open trade as due
            ticket_id, expired = await asyncio.gather(
                self.db.open_ticket(trade_id, ACCEPTER), self.db.expire_due_trades(now=far_future)
            )
            status = (await self.db.get_trade(trade_id))["status"]
            if ticket_id is not None:
                self.assertEqual((status, trade_id in expired), ("IN_TICKET", False))
            else:
                self.assertEqual((status, trade_id in expired), ("EXPIRED", True))
            await self.db.execute("DELETE FROM trades WHERE id = ?", (trade_id,))


class WiringTest(unittest.IsolatedAsyncioTestCase):
    async def test_every_command_registers_and_the_expiry_loop_runs(self) -> None:
        # load_extension swaps fresh module objects into sys.modules. Put the originals back
        # afterwards, or other tests that patch "cogs.tickets.X" would patch the wrong copy.
        originals = {n: m for n, m in sys.modules.items() if n.startswith("cogs.")}
        self.addCleanup(lambda: sys.modules.update(originals))
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.default())
        bot.db = None

        async def never_ready() -> None:
            await asyncio.Event().wait()

        bot.wait_until_ready = never_ready
        for extension in ("admin", "trades", "tickets", "profiles", "extras"):
            await bot.load_extension(f"cogs.{extension}")
        names = {c.qualified_name for c in bot.tree.walk_commands()}
        for expected in (
            "profile", "leaderboard", "search", "mytrades", "wishlist add", "wishlist remove",
            "wishlist list", "report", "tradeban", "tradeunban", "stats",
        ):
            self.assertIn(expected, names)
        cog = bot.get_cog("Extras")
        self.assertTrue(cog.expiry_loop.is_running())
        await bot.unload_extension("cogs.extras")
        await asyncio.sleep(0)
        self.assertFalse(cog.expiry_loop.is_running())

    async def test_the_staff_commands_are_guarded_by_the_staff_check(self) -> None:
        extras = Extras(SimpleNamespace(db=None))
        for command in (extras.tradeban, extras.tradeunban):
            self.assertTrue(command.checks, command.name)
        self.assertEqual(
            {c.name for c in extras.walk_app_commands()},
            {"search", "mytrades", "report", "tradeban", "tradeunban", "stats",
             "wishlist", "add", "remove", "list"},
        )


if __name__ == "__main__":
    unittest.main()
