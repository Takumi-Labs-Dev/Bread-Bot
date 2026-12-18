"""Vouching through the ticket cog: buttons, modal, completion and the staff Resolve."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import discord

from cogs.tickets import Tickets, VouchModal, clean_comment, parse_rating
from database import Database
from tests.support import (
    ACCEPTER,
    GUILD_ID,
    OUTSIDER,
    POSTER,
    STAFF,
    FakeBot,
    FakeInteraction,
    make_history_message,
    make_trade_and_ticket,
    make_user,
    transcripts_sent,
)


class Harness:
    """A database, a fake bot and a Tickets cog. Can be rebuilt over the same database
    file to imitate the bot restarting."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.db: Database
        self.bot: FakeBot
        self.cog: Tickets
        self._next_channel = 7000

    async def start(self) -> None:
        self.db = Database(self.path)
        await self.db.connect()
        self.bot = FakeBot(self.db)
        self.cog = Tickets(self.bot)
        self.bot.cogs["Tickets"] = self.cog

    async def stop(self) -> None:
        await self.db.close()

    async def new_ticket(self, **kwargs) -> tuple[int, int, MagicMock]:
        self._next_channel += 1
        channel = self.bot.add_channel(
            self._next_channel,
            [make_history_message(POSTER, "hi"), make_history_message(ACCEPTER, "hello")],
        )
        trade_id, ticket_id = await make_trade_and_ticket(
            self.db, channel_id=self._next_channel, **kwargs
        )
        return trade_id, ticket_id, channel

    def as_user(self, user_id: int, channel_id: int, *, staff: bool = False) -> FakeInteraction:
        return FakeInteraction(self.bot, make_user(user_id, staff=staff), channel_id)

    async def press(self, action, user_id, trade_id, ticket_id, channel_id, *, staff=False):
        interaction = self.as_user(user_id, channel_id, staff=staff)
        await self.cog.handle_button(interaction, action, trade_id, ticket_id)
        return interaction

    async def vouch(self, user_id, trade_id, ticket_id, channel_id, rating="5", comment="great"):
        interaction = self.as_user(user_id, channel_id)
        await self.cog.submit_vouch(interaction, trade_id, ticket_id, rating, comment)
        return interaction


class CogTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.h = Harness(Path(self._tmp.name) / "bot.db")
        await self.h.start()
        self.addAsyncCleanup(self._stop)

    async def _stop(self) -> None:
        await self.h.stop()


class InputTest(unittest.TestCase):
    def test_rating_accepts_only_1_to_5(self) -> None:
        for good in "12345":
            self.assertEqual(parse_rating(good), int(good))
        self.assertEqual(parse_rating(" 4 "), 4)
        for bad in ("", " ", "0", "6", "10", "-1", "4.5", "five", "٥", "5/5"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                parse_rating(bad)

    def test_comment_is_required_trimmed_and_limited(self) -> None:
        self.assertEqual(clean_comment("  fast \n and   fair "), "fast and fair")
        for bad in ("", "   \n  ", "x" * 301):
            with self.assertRaises(ValueError, msg=repr(bad)):
                clean_comment(bad)
        self.assertEqual(len(clean_comment("x" * 300)), 300)


class WhoCanVouchTest(CogTestCase):
    async def test_an_outsider_pressing_vouch_gets_no_form(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()
        i = await self.h.press("vouch", OUTSIDER, trade_id, ticket_id, channel.id)
        self.assertIn("Only the two traders and staff", i.said)
        self.assertIsNone(i.response.modal)

    async def test_staff_who_are_not_traders_cannot_vouch_either(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()
        i = await self.h.press("vouch", STAFF, trade_id, ticket_id, channel.id, staff=True)
        self.assertIn("Only the two traders can vouch", i.said)
        self.assertIsNone(i.response.modal)

    async def test_a_forged_submit_from_an_outsider_saves_nothing(self) -> None:
        """Even without the button, calling the submit path directly is refused."""
        trade_id, ticket_id, channel = await self.h.new_ticket()
        for user_id in (OUTSIDER, STAFF):
            i = await self.h.vouch(user_id, trade_id, ticket_id, channel.id)
            self.assertIn("Only the two traders can vouch", i.said)
        self.assertEqual(await self.h.db.ticket_vouches(ticket_id), [])
        self.assertEqual((await self.h.db.get_trade(trade_id))["status"], "IN_TICKET")

    async def test_a_submit_from_the_wrong_channel_is_refused(self) -> None:
        trade_id, ticket_id, _ = await self.h.new_ticket()
        i = await self.h.vouch(POSTER, trade_id, ticket_id, channel_id=424242)
        self.assertIn("isn't valid", i.said)
        self.assertEqual(await self.h.db.ticket_vouches(ticket_id), [])

    async def test_a_submit_with_a_mismatched_trade_id_is_refused(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()
        i = await self.h.vouch(POSTER, trade_id + 1, ticket_id, channel.id)
        self.assertIn("isn't valid", i.said)
        self.assertEqual(await self.h.db.ticket_vouches(ticket_id), [])

    async def test_a_trader_gets_the_form_and_it_carries_no_target(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()
        i = await self.h.press("vouch", POSTER, trade_id, ticket_id, channel.id)
        modal = i.response.modal
        self.assertIsInstance(modal, VouchModal)
        self.assertEqual(modal.children, [modal.rating, modal.comment])  # no target field
        self.assertEqual(modal.rating.max_length, 1)

    async def test_the_modal_hands_its_fields_to_the_cog(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()
        modal = (await self.h.press("vouch", POSTER, trade_id, ticket_id, channel.id)).response.modal
        modal.rating._value = "4"
        modal.comment._value = "smooth trade"
        i = self.h.as_user(POSTER, channel.id)
        await modal.on_submit(i)
        (vouch,) = await self.h.db.ticket_vouches(ticket_id)
        self.assertEqual((vouch["rating"], vouch["comment"], vouch["target_id"]), (4, "smooth trade", ACCEPTER))

    async def test_bad_input_saves_nothing_and_says_how_to_retry(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()
        for rating, comment in (("0", "ok"), ("6", "ok"), ("x", "ok"), ("5", ""), ("5", "   ")):
            i = await self.h.vouch(POSTER, trade_id, ticket_id, channel.id, rating, comment)
            self.assertIn("Press **Vouch** to try again", i.said)
        self.assertEqual(await self.h.db.ticket_vouches(ticket_id), [])


class DoubleClickTest(CogTestCase):
    async def test_double_click_and_double_submit_save_one_vouch(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()
        # Two clicks before either form is submitted: both get a form.
        first = await self.h.press("vouch", POSTER, trade_id, ticket_id, channel.id)
        second = await self.h.press("vouch", POSTER, trade_id, ticket_id, channel.id)
        self.assertIsNotNone(first.response.modal)
        self.assertIsNotNone(second.response.modal)

        # Both forms get submitted at the same moment.
        a, b = await asyncio.gather(
            self.h.vouch(POSTER, trade_id, ticket_id, channel.id, "5", "one"),
            self.h.vouch(POSTER, trade_id, ticket_id, channel.id, "1", "two"),
        )
        saved = [i for i in (a, b) if "Vouch saved" in i.said]
        refused = [i for i in (a, b) if "already vouched" in i.said]
        self.assertEqual((len(saved), len(refused)), (1, 1))
        self.assertEqual(len(await self.h.db.ticket_vouches(ticket_id)), 1)
        self.assertEqual((await self.h.db.get_trade(trade_id))["status"], "IN_TICKET")

    async def test_pressing_vouch_after_vouching_opens_no_form(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()
        await self.h.vouch(POSTER, trade_id, ticket_id, channel.id)
        again = await self.h.press("vouch", POSTER, trade_id, ticket_id, channel.id)
        self.assertIn("already vouched", again.said)
        self.assertIsNone(again.response.modal)

    async def test_both_traders_submitting_at_once_complete_the_trade_once(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()
        await asyncio.gather(
            self.h.vouch(POSTER, trade_id, ticket_id, channel.id, "5", "from poster"),
            self.h.vouch(ACCEPTER, trade_id, ticket_id, channel.id, "4", "from accepter"),
        )
        self.assertEqual((await self.h.db.get_trade(trade_id))["status"], "COMPLETED")
        self.assertEqual(transcripts_sent(self.h.bot.log_channel), 1)
        announcements = [c for c in channel.send.await_args_list if "is complete" in c.args[0]]
        self.assertEqual(len(announcements), 1)
        self.h.bot.trades.refresh_post.assert_awaited_once_with(trade_id)


class CompletionTest(CogTestCase):
    async def test_second_vouch_completes_updates_post_and_saves_transcript(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()

        first = await self.h.vouch(POSTER, trade_id, ticket_id, channel.id, "5", "Quick and honest")
        self.assertIn("counts once", first.said)
        # Still pending: nothing completed, nothing counted, no transcript, no ratings shown.
        self.assertEqual((await self.h.db.get_trade(trade_id))["status"], "IN_TICKET")
        self.assertEqual(await self.h.db.vouch_count(GUILD_ID, ACCEPTER), 0)
        self.assertEqual(transcripts_sent(self.h.bot.log_channel), 0)
        self.h.bot.trades.refresh_post.assert_not_awaited()
        said_in_ticket = " ".join(str(c.args[0]) for c in channel.send.await_args_list)
        self.assertNotIn("Quick and honest", said_in_ticket)
        self.assertNotIn("5/5", said_in_ticket)

        second = await self.h.vouch(ACCEPTER, trade_id, ticket_id, channel.id, "4", "Smooth")
        self.assertIn("trade is complete", second.said)

        self.assertEqual((await self.h.db.get_trade(trade_id))["status"], "COMPLETED")
        self.assertEqual((await self.h.db.get_ticket(ticket_id))["status"], "COMPLETED")
        self.assertEqual(await self.h.db.vouch_count(GUILD_ID, ACCEPTER), 1)
        self.assertEqual(await self.h.db.vouch_count(GUILD_ID, POSTER), 1)
        # The original post was re-rendered, and the ticket message too.
        self.h.bot.trades.refresh_post.assert_awaited_once_with(trade_id)
        channel.get_partial_message.return_value.edit.assert_awaited()
        # The ratings are revealed now, and the transcript (which includes them) is saved.
        announcement = next(
            c.args[0] for c in channel.send.await_args_list if "is complete" in c.args[0]
        )
        for expected in ("5/5", "Quick and honest", "4/5", "Smooth"):
            self.assertIn(expected, announcement)
        self.assertEqual(transcripts_sent(self.h.bot.log_channel), 1)
        self.assertEqual((await self.h.db.get_ticket(ticket_id))["transcript_saved"], 1)

    async def test_comments_cannot_ping_anyone(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()
        await self.h.vouch(POSTER, trade_id, ticket_id, channel.id, "5", "@everyone <@&50> hi")
        await self.h.vouch(ACCEPTER, trade_id, ticket_id, channel.id, "5", "fine")
        call = next(c for c in channel.send.await_args_list if "is complete" in c.args[0])
        self.assertNotIn("@everyone", call.args[0].replace("@\u200beveryone", ""))
        self.assertEqual(call.kwargs["allowed_mentions"].to_dict(), discord.AllowedMentions.none().to_dict())

    async def test_vouching_after_completion_is_refused(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()
        await self.h.vouch(POSTER, trade_id, ticket_id, channel.id)
        await self.h.vouch(ACCEPTER, trade_id, ticket_id, channel.id)
        late = await self.h.press("vouch", POSTER, trade_id, ticket_id, channel.id)
        self.assertIn("already completed", late.said)
        late_submit = await self.h.vouch(POSTER, trade_id, ticket_id, channel.id)
        self.assertIn("already completed", late_submit.said)
        self.assertEqual(len(await self.h.db.ticket_vouches(ticket_id)), 2)

    async def test_a_failing_transcript_does_not_undo_the_completion_and_close_retries(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()
        log_channel = self.h.bot.log_channel
        log_channel.send.side_effect = discord.Forbidden(MagicMock(status=403, reason="no"), "no")
        await self.h.vouch(POSTER, trade_id, ticket_id, channel.id)
        await self.h.vouch(ACCEPTER, trade_id, ticket_id, channel.id)

        self.assertEqual((await self.h.db.get_trade(trade_id))["status"], "COMPLETED")
        self.assertEqual((await self.h.db.get_ticket(ticket_id))["transcript_saved"], 0)
        self.h.bot.trades.refresh_post.assert_awaited_once_with(trade_id)  # post still updated

        # The log channel works again; closing the ticket saves the transcript first.
        log_channel.send.side_effect = None
        with patch("cogs.tickets.CLOSE_DELAY_SECONDS", 0):
            closer = self.h.as_user(ACCEPTER, channel.id)
            await self.h.cog._close(closer, ticket_id)
        # Two upload attempts in all: the one that failed at completion and the retry.
        self.assertEqual(transcripts_sent(log_channel), 2)
        ticket = await self.h.db.get_ticket(ticket_id)
        self.assertEqual(ticket["transcript_saved"], 1)
        self.assertIsNotNone(ticket["closed_at"])
        channel.delete.assert_awaited_once()

    async def test_closing_a_completed_ticket_does_not_upload_a_second_transcript(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()
        await self.h.vouch(POSTER, trade_id, ticket_id, channel.id)
        await self.h.vouch(ACCEPTER, trade_id, ticket_id, channel.id)
        with patch("cogs.tickets.CLOSE_DELAY_SECONDS", 0):
            await self.h.cog._close(self.h.as_user(POSTER, channel.id), ticket_id)
        self.assertEqual(transcripts_sent(self.h.bot.log_channel), 1)
        channel.delete.assert_awaited_once()

    async def test_startup_repair_finishes_a_completion_the_bot_never_got_to(self) -> None:
        """The trade completed in the database, then the bot stopped before the rest."""
        trade_id, ticket_id, channel = await self.h.new_ticket()
        await self.h.db.add_vouch(ticket_id, POSTER, 5, "a")
        await self.h.db.add_vouch(ticket_id, ACCEPTER, 5, "b")
        self.assertEqual(transcripts_sent(self.h.bot.log_channel), 0)

        ticket = await self.h.db.get_ticket(ticket_id)
        self.assertEqual(await self.h.cog._reconcile_ticket(MagicMock(), ticket), 1)
        self.h.bot.trades.refresh_post.assert_awaited_once_with(trade_id)
        self.assertEqual(transcripts_sent(self.h.bot.log_channel), 1)

        ticket = await self.h.db.get_ticket(ticket_id)
        self.assertEqual(await self.h.cog._reconcile_ticket(MagicMock(), ticket), 0)  # now a no-op
        self.assertEqual(transcripts_sent(self.h.bot.log_channel), 1)


class CancelTest(CogTestCase):
    async def test_cancel_after_one_vouch_means_the_vouch_never_counts(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()
        await self.h.vouch(POSTER, trade_id, ticket_id, channel.id, "5", "great")

        self.assertTrue(
            await self.h.cog.end_cancelled(ticket_id, reopen=True, notice="Cancelled.")
        )
        self.assertEqual(await self.h.db.ticket_vouches(ticket_id), [])
        self.assertEqual((await self.h.db.get_trade(trade_id))["status"], "OPEN")
        self.assertEqual(await self.h.db.vouch_count(GUILD_ID, ACCEPTER), 0)

        # The other trader's Vouch button now does nothing useful, and neither does a
        # form that was already open when the cancel happened.
        late_press = await self.h.press("vouch", ACCEPTER, trade_id, ticket_id, channel.id)
        self.assertIn("already cancelled", late_press.said)
        self.assertIsNone(late_press.response.modal)
        late_submit = await self.h.vouch(ACCEPTER, trade_id, ticket_id, channel.id)
        self.assertIn("already cancelled", late_submit.said)
        self.assertEqual(await self.h.db.ticket_vouches(ticket_id), [])

    async def test_vouch_cancel_reaccept_does_not_double_count(self) -> None:
        """The farming attempt: vouch, cancel, accept again, vouch again."""
        trade_id, ticket_id, channel = await self.h.new_ticket()
        await self.h.vouch(POSTER, trade_id, ticket_id, channel.id)
        await self.h.cog.end_cancelled(ticket_id, reopen=True, notice="Cancelled.")

        second_ticket = await self.h.db.open_ticket(trade_id, ACCEPTER)
        await self.h.db.set_ticket_channel(second_ticket, channel.id + 500)
        self.h.bot.add_channel(channel.id + 500)
        await self.h.vouch(POSTER, trade_id, second_ticket, channel.id + 500)
        await self.h.vouch(ACCEPTER, trade_id, second_ticket, channel.id + 500)

        self.assertEqual(await self.h.db.vouch_count(GUILD_ID, POSTER), 1)
        self.assertEqual(await self.h.db.vouch_count(GUILD_ID, ACCEPTER), 1)


class RestartTest(unittest.IsolatedAsyncioTestCase):
    async def test_restart_between_the_two_vouches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first_run = Harness(Path(tmp) / "bot.db")
            await first_run.start()
            # Closed twice on the happy path (harmless); on a failure it still gets closed,
            # so a failing test can't leave the SQLite thread running and hang the run.
            self.addAsyncCleanup(first_run.stop)
            trade_id, ticket_id, channel = await first_run.new_ticket()
            await first_run.vouch(POSTER, trade_id, ticket_id, channel.id, "5", "before restart")
            self.assertEqual((await first_run.db.get_trade(trade_id))["status"], "IN_TICKET")
            await first_run.stop()  # the bot goes down

            second_run = Harness(Path(tmp) / "bot.db")  # and comes back, with nothing in memory
            await second_run.start()
            self.addAsyncCleanup(second_run.stop)
            second_run.bot.add_channel(
                channel.id, [make_history_message(POSTER, "hi"), make_history_message(ACCEPTER, "hello")]
            )

            # The first trader is still known to have vouched.
            again = await second_run.press("vouch", POSTER, trade_id, ticket_id, channel.id)
            self.assertIn("already vouched", again.said)
            self.assertIsNone(again.response.modal)

            # The second trader's vouch completes the trade, including the follow-up steps.
            done = await second_run.vouch(ACCEPTER, trade_id, ticket_id, channel.id, "4", "after restart")
            self.assertIn("trade is complete", done.said)
            self.assertEqual((await second_run.db.get_trade(trade_id))["status"], "COMPLETED")
            self.assertEqual(await second_run.db.vouch_count(GUILD_ID, ACCEPTER), 1)
            self.assertEqual(await second_run.db.vouch_count(GUILD_ID, POSTER), 1)
            second_run.bot.trades.refresh_post.assert_awaited_once_with(trade_id)
            self.assertEqual(transcripts_sent(second_run.bot.log_channel), 1)
            # The ratings given before the restart are revealed with the one given after it.
            new_channel = second_run.bot.channels[channel.id]
            text = next(c.args[0] for c in new_channel.send.await_args_list if "is complete" in c.args[0])
            self.assertIn("before restart", text)
            self.assertIn("after restart", text)


class ResolveTest(CogTestCase):
    async def test_traders_cannot_resolve_even_if_they_are_staff(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()
        await self.h.vouch(POSTER, trade_id, ticket_id, channel.id)

        plain = await self.h.press("resolve", ACCEPTER, trade_id, ticket_id, channel.id)
        self.assertIn("Only staff", plain.said)
        staff_trader = await self.h.press("resolve", POSTER, trade_id, ticket_id, channel.id, staff=True)
        self.assertIn("another staff member", staff_trader.said)
        self.assertEqual((await self.h.db.get_trade(trade_id))["status"], "IN_TICKET")

    async def test_staff_cannot_resolve_when_nobody_vouched(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()
        i = await self.h.press("resolve", STAFF, trade_id, ticket_id, channel.id, staff=True)
        self.assertIn("Nobody has vouched", i.said)
        self.assertIsNone(i.response.view)

    async def test_staff_resolves_a_one_sided_trade(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()
        await self.h.vouch(POSTER, trade_id, ticket_id, channel.id, "5", "all good")

        prompt = await self.h.press("resolve", STAFF, trade_id, ticket_id, channel.id, staff=True)
        self.assertIn(f"<@{ACCEPTER}> hasn't vouched", prompt.said)
        self.assertEqual((await self.h.db.get_trade(trade_id))["status"], "IN_TICKET")  # not yet

        confirm = self.h.as_user(STAFF, channel.id, staff=True)
        await prompt.response.view.confirm.callback(confirm)
        self.assertIn("marked complete", confirm.said)

        self.assertEqual((await self.h.db.get_trade(trade_id))["status"], "COMPLETED")
        self.assertEqual(await self.h.db.vouch_count(GUILD_ID, ACCEPTER), 1)
        self.assertEqual(await self.h.db.vouch_count(GUILD_ID, POSTER), 0)
        self.h.bot.trades.refresh_post.assert_awaited_once_with(trade_id)
        self.assertEqual(transcripts_sent(self.h.bot.log_channel), 1)
        text = next(c.args[0] for c in channel.send.await_args_list if "is complete" in c.args[0])
        self.assertIn(f"<@{STAFF}>", text)
        self.assertIn(f"<@{ACCEPTER}> didn't vouch", text)

        late = await self.h.vouch(ACCEPTER, trade_id, ticket_id, channel.id)
        self.assertIn("already completed", late.said)

    async def test_staff_who_lose_the_role_before_confirming_are_refused(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()
        await self.h.vouch(POSTER, trade_id, ticket_id, channel.id)
        prompt = await self.h.press("resolve", STAFF, trade_id, ticket_id, channel.id, staff=True)

        confirm = self.h.as_user(STAFF, channel.id, staff=False)  # role removed meanwhile
        await prompt.response.view.confirm.callback(confirm)
        self.assertIn("permission", confirm.said)
        self.assertEqual((await self.h.db.get_trade(trade_id))["status"], "IN_TICKET")

    async def test_resolve_button_is_disabled_once_the_ticket_has_ended(self) -> None:
        trade_id, ticket_id, channel = await self.h.new_ticket()
        active = self.h.cog.ticket_view(await self.h.db.get_ticket(ticket_id))
        self.assertFalse(any(item.item.disabled for item in active.children))
        await self.h.vouch(POSTER, trade_id, ticket_id, channel.id)
        await self.h.vouch(ACCEPTER, trade_id, ticket_id, channel.id)
        ended = self.h.cog.ticket_view(await self.h.db.get_ticket(ticket_id))
        disabled = {item.action for item in ended.children if item.item.disabled}
        self.assertEqual(disabled, {"vouch", "cancel", "resolve"})  # Call Staff and Close stay on


if __name__ == "__main__":
    unittest.main()
