"""/profile, /leaderboard, rank thresholds and the pager."""

import tempfile
import unittest
from pathlib import Path

from cogs.profiles import (
    LEADERBOARD_PAGE_SIZE,
    PagedView,
    Profiles,
    completion_rate,
    next_rank,
    rank_for,
)
from database import Database
from tests.support import (
    ACCEPTER,
    OUTSIDER,
    POSTER,
    FakeBot,
    FakeInteraction,
    make_trade_and_ticket,
    make_user,
    post_trade,
    seed_completed,
    seed_trade,
    seed_vouch,
)


class ProfilesCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db = Database(Path(self._tmp.name) / "bot.db")
        await self.db.connect()
        self.addAsyncCleanup(self.db.close)
        self.bot = FakeBot(self.db)
        self.cog = Profiles(self.bot)

    def ix(self, user_id: int = POSTER) -> FakeInteraction:
        return FakeInteraction(self.bot, make_user(user_id), 1)

    @staticmethod
    def field(embed, name: str) -> str:
        return next(f.value for f in embed.fields if f.name == name)

    async def profile_of(self, user_id: int):
        interaction = self.ix()
        await self.cog.show_profile(interaction, make_user(user_id))
        return interaction.embeds[-1]


class RankTest(unittest.TestCase):
    def test_thresholds(self) -> None:
        expected = {
            0: "New", 1: "New", 4: "New",
            5: "Trusted", 6: "Trusted", 24: "Trusted",
            25: "Veteran", 26: "Veteran", 49: "Veteran",
            50: "Elite", 51: "Elite", 99: "Elite",
            100: "Legend", 101: "Legend", 5000: "Legend",
        }
        for vouches, name in expected.items():
            self.assertEqual(rank_for(vouches)[0], name, f"{vouches} vouches")

    def test_every_rank_has_a_badge(self) -> None:
        self.assertEqual(len({rank_for(n)[1] for n in (0, 5, 25, 50, 100)}), 5)

    def test_next_rank(self) -> None:
        self.assertEqual(next_rank(0), ("Trusted", 5))
        self.assertEqual(next_rank(4), ("Trusted", 5))
        self.assertEqual(next_rank(5), ("Veteran", 25))
        self.assertEqual(next_rank(99), ("Legend", 100))
        self.assertIsNone(next_rank(100))
        self.assertIsNone(next_rank(250))

    def test_completion_rate(self) -> None:
        self.assertEqual(completion_rate(0, 0), "—")
        self.assertEqual(completion_rate(3, 1), "75%")
        self.assertEqual(completion_rate(1, 2), "33%")
        self.assertEqual(completion_rate(0, 4), "0%")
        self.assertEqual(completion_rate(5, 0), "100%")


class ProfileTest(ProfilesCase):
    async def test_a_member_with_no_data_at_all(self) -> None:
        embed = await self.profile_of(4242)
        self.assertIn("New", self.field(embed, "Rank"))
        self.assertIn("Next: Trusted at 5 vouches", self.field(embed, "Rank"))
        self.assertEqual(self.field(embed, "Vouches"), "⭐ 0")
        self.assertEqual(self.field(embed, "Average rating"), "—")
        self.assertEqual(self.field(embed, "Completed trades"), "0")
        self.assertEqual(self.field(embed, "Cancelled trades"), "0")
        self.assertEqual(self.field(embed, "Completion rate"), "—")
        self.assertEqual(self.field(embed, "Active listings"), "0")
        self.assertEqual(self.field(embed, "Vouch comments"), "No vouches yet.")
        self.assertIn("<t:", self.field(embed, "Joined the server"))

    async def test_a_member_who_has_not_joined_data_shows_a_dash(self) -> None:
        member = make_user(4242)
        member.joined_at = None  # Discord can omit it
        interaction = self.ix()
        await self.cog.show_profile(interaction, member)
        self.assertEqual(self.field(interaction.embeds[-1], "Joined the server"), "—")

    async def test_stats_add_up(self) -> None:
        # Three completed trades (4, 5 and 3 stars for POSTER), one cancelled (its listing
        # reopened), and two more open listings.
        for rating in (4, 5, 3):
            await seed_completed(self.db, ACCEPTER, POSTER, to_accepter=rating, comment="ok")
        await seed_trade(self.db, POSTER, ACCEPTER, trade_status="OPEN", ticket_status="CANCELLED")
        await post_trade(self.db, POSTER)
        await post_trade(self.db, POSTER)

        embed = await self.profile_of(POSTER)
        self.assertEqual(self.field(embed, "Vouches"), "⭐ 3")
        self.assertEqual(self.field(embed, "Average rating"), "4.0 / 5")
        self.assertEqual(self.field(embed, "Completed trades"), "3")
        self.assertEqual(self.field(embed, "Cancelled trades"), "1")
        self.assertEqual(self.field(embed, "Completion rate"), "75%")
        # The cancelled trade's listing reopened, so it counts alongside the two new ones.
        self.assertEqual(self.field(embed, "Active listings"), "3")
        # The other trader's profile counts the same trades from their side.
        other = await self.profile_of(ACCEPTER)
        self.assertEqual(self.field(other, "Completed trades"), "3")
        self.assertEqual(self.field(other, "Vouches"), "⭐ 0")  # POSTER never vouched back

    async def test_last_five_comments_newest_first_and_safe(self) -> None:
        for n in range(1, 8):
            await seed_completed(self.db, 3000 + n, POSTER, to_accepter=5, comment=f"comment {n}")
        embed = await self.profile_of(POSTER)
        text = self.field(embed, "Last 5 vouch comments")
        lines = text.split("\n")
        self.assertEqual(len(lines), 5)
        self.assertIn("comment 7", lines[0])
        self.assertIn("comment 3", lines[4])
        self.assertNotIn("comment 2", text)
        self.assertLessEqual(len(text), 1024)

    async def test_comments_cannot_ping_or_break_the_field_limit(self) -> None:
        nasty = "@everyone <@123456789012345678> " + "**x** " * 200
        for n in range(5):
            await seed_completed(self.db, 3000 + n, POSTER, to_accepter=1, comment=nasty)
        text = self.field(await self.profile_of(POSTER), "Last 5 vouch comments")
        self.assertNotIn("@everyone", text)
        self.assertNotIn("<@123456789012345678>", text)
        self.assertLessEqual(len(text), 1024)

    async def test_pending_and_cancelled_vouches_never_show(self) -> None:
        # A vouch on a trade still in its ticket, and one left on a cancelled trade.
        trade_id, ticket_id = await make_trade_and_ticket(self.db)
        await self.db.add_vouch(ticket_id, ACCEPTER, 5, "pending")
        trade2, ticket2 = await seed_trade(
            self.db, 3001, POSTER, trade_status="OPEN", ticket_status="CANCELLED"
        )
        await seed_vouch(self.db, trade2, ticket2, 3001, POSTER, 5, "stale")

        embed = await self.profile_of(POSTER)
        self.assertEqual(self.field(embed, "Vouches"), "⭐ 0")
        self.assertEqual(self.field(embed, "Vouch comments"), "No vouches yet.")
        self.assertEqual(self.field(embed, "Average rating"), "—")

    async def test_rank_changes_exactly_at_five_vouches(self) -> None:
        for n in range(4):
            await seed_completed(self.db, 3000 + n, POSTER)
        self.assertIn("New", self.field(await self.profile_of(POSTER), "Rank"))
        await seed_completed(self.db, 3999, POSTER)
        rank = self.field(await self.profile_of(POSTER), "Rank")
        self.assertIn("Trusted", rank)
        self.assertIn("Next: Veteran at 25", rank)

    async def test_a_real_completed_trade_shows_up_in_both_profiles(self) -> None:
        trade_id, ticket_id = await make_trade_and_ticket(self.db)
        await self.db.add_vouch(ticket_id, POSTER, 5, "great")
        await self.db.add_vouch(ticket_id, ACCEPTER, 4, "good")
        for user_id, rating in ((ACCEPTER, "5.0"), (POSTER, "4.0")):
            embed = await self.profile_of(user_id)
            self.assertEqual(self.field(embed, "Vouches"), "⭐ 1")
            self.assertEqual(self.field(embed, "Average rating"), f"{rating} / 5")
            self.assertEqual(self.field(embed, "Completed trades"), "1")


class LeaderboardTest(ProfilesCase):
    async def seed_board(self, members: int) -> dict[int, tuple[int, float]]:
        """Member 2000+i gets 1 + i % 4 vouches; the rating varies so there are ties and
        non-ties. Returns {user_id: (vouches, average rating)}."""
        expected = {}
        for i in range(members):
            user_id = 2000 + i
            ratings = [1 + (i + k) % 5 for k in range(1 + i % 4)]
            for k, rating in enumerate(ratings):
                await seed_completed(self.db, 6000 + i * 10 + k, user_id, to_accepter=rating)
            expected[user_id] = (len(ratings), sum(ratings) / len(ratings))
        return expected

    @staticmethod
    def rows(embed) -> list[str]:
        return embed.description.split("\n")

    async def open_board(self, user_id: int = OUTSIDER):
        interaction = self.ix(user_id)
        await self.cog.show_leaderboard(interaction)
        return interaction

    async def click(self, view, button: str, user_id: int = OUTSIDER) -> FakeInteraction:
        interaction = self.ix(user_id)
        await getattr(view, button).callback(interaction)
        return interaction

    async def test_empty_leaderboard(self) -> None:
        i = await self.open_board()
        self.assertIn("No vouches yet", i.embeds[-1].description)
        self.assertIsNone(i.response.view)  # nothing to page through

    async def test_one_page_has_no_buttons(self) -> None:
        await self.seed_board(LEADERBOARD_PAGE_SIZE)  # exactly one full page
        i = await self.open_board()
        self.assertEqual(len(self.rows(i.embeds[-1])), LEADERBOARD_PAGE_SIZE)
        self.assertIsNone(i.response.view)

    async def test_eleven_members_need_two_pages(self) -> None:
        await self.seed_board(LEADERBOARD_PAGE_SIZE + 1)
        i = await self.open_board()
        self.assertIsNotNone(i.response.view)
        self.assertEqual(i.embeds[-1].footer.text, "Page 1/2 · 11 members")

    async def test_pages_in_order_without_repeats_or_gaps(self) -> None:
        expected = await self.seed_board(23)
        order = sorted(expected, key=lambda u: (-expected[u][0], -expected[u][1], u))

        first = await self.open_board()
        view = first.response.view
        self.assertTrue(view.previous.disabled)
        self.assertFalse(view.next.disabled)
        seen = []

        def ids(embed) -> list[int]:
            return [int(line.split("<@")[1].split(">")[0]) for line in self.rows(embed)]

        seen += ids(first.embeds[-1])
        self.assertEqual(len(seen), 10)
        self.assertTrue(self.rows(first.embeds[-1])[0].startswith("🥇"))
        self.assertTrue(self.rows(first.embeds[-1])[2].startswith("🥉"))
        self.assertTrue(self.rows(first.embeds[-1])[3].startswith("**4.**"))

        second = await self.click(view, "next")
        self.assertTrue(self.rows(second.embeds[-1])[0].startswith("**11.**"))
        self.assertFalse(view.previous.disabled)
        self.assertFalse(view.next.disabled)
        seen += ids(second.embeds[-1])

        third = await self.click(view, "next")
        self.assertEqual(len(self.rows(third.embeds[-1])), 3)
        self.assertTrue(view.next.disabled)
        self.assertEqual(third.embeds[-1].footer.text, "Page 3/3 · 23 members")
        seen += ids(third.embeds[-1])

        self.assertEqual(seen, order)  # best first, ties broken the same way on every page
        self.assertEqual(len(set(seen)), 23)

        back = await self.click(view, "previous")
        self.assertEqual(back.embeds[-1].footer.text, "Page 2/3 · 23 members")

    async def test_vouches_on_unfinished_trades_do_not_rank(self) -> None:
        trade_id, ticket_id = await seed_trade(
            self.db, 1, 2, trade_status="IN_TICKET", ticket_status="ACTIVE"
        )
        await seed_vouch(self.db, trade_id, ticket_id, 1, 2)
        i = await self.open_board()
        self.assertIn("No vouches yet", i.embeds[-1].description)

    async def test_the_page_follows_the_data_when_it_shrinks(self) -> None:
        await self.seed_board(23)
        i = await self.open_board()
        view = i.response.view
        await self.click(view, "next")
        await self.click(view, "next")  # on page 3
        self.assertEqual(view.page, 2)

        # Most of the board disappears while the buttons are still on screen.
        await self.db.execute("DELETE FROM vouches WHERE target_id >= 2005")
        stale = await self.click(view, "next")  # a click the buttons would no longer allow
        self.assertEqual(view.page, 0)  # only 5 members left: one page
        self.assertEqual(len(self.rows(stale.embeds[-1])), 5)
        self.assertTrue(view.previous.disabled)
        self.assertTrue(view.next.disabled)

    async def test_only_the_person_who_asked_can_use_the_buttons(self) -> None:
        await self.seed_board(15)
        i = await self.open_board(user_id=POSTER)
        view = i.response.view
        stranger = self.ix(ACCEPTER)
        self.assertFalse(await view.interaction_check(stranger))
        self.assertIn("Only the person who ran the command", stranger.said)
        self.assertTrue(await view.interaction_check(self.ix(POSTER)))

    async def test_pager_removes_its_buttons_when_it_times_out(self) -> None:
        await self.seed_board(15)
        i = await self.open_board()
        edits = []

        async def edit_original_response(**kwargs):
            edits.append(kwargs)

        i.edit_original_response = edit_original_response
        await i.response.view.on_timeout()
        self.assertEqual(edits, [{"view": None}])


class PagedViewTest(unittest.IsolatedAsyncioTestCase):
    async def test_empty_source_is_one_page(self) -> None:
        import discord

        async def source(page: int):
            return discord.Embed(description="nothing"), 1

        bot = FakeBot(None)
        interaction = FakeInteraction(bot, make_user(POSTER), 1)
        view = PagedView(POSTER, source)
        await view.start(interaction)
        self.assertIsNone(interaction.response.view)
        self.assertEqual((view.page, view.page_count), (0, 1))


if __name__ == "__main__":
    unittest.main()
