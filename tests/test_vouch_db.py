"""Vouching rules at the database level, where they are actually enforced."""

import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path

from database import SCHEMA, Database
from tests.support import ACCEPTER, GUILD_ID, OUTSIDER, POSTER, make_trade_and_ticket


class DbTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "bot.db"
        self.db = Database(self.path)
        await self.db.connect()
        self.addCleanup(self._tmp.cleanup)
        self.addAsyncCleanup(self.db.close)

    async def statuses(self, trade_id: int, ticket_id: int) -> tuple[str, str]:
        trade = await self.db.get_trade(trade_id)
        ticket = await self.db.get_ticket(ticket_id)
        return trade["status"], ticket["status"]


class VouchRulesTest(DbTestCase):
    async def test_both_vouch_completes_and_counts(self) -> None:
        trade_id, ticket_id = await make_trade_and_ticket(self.db)
        first = await self.db.add_vouch(ticket_id, POSTER, 5, "great")
        self.assertEqual((first.status, first.target_id), ("recorded", ACCEPTER))
        second = await self.db.add_vouch(ticket_id, ACCEPTER, 4, "fine")
        self.assertEqual((second.status, second.target_id), ("completed", POSTER))

        self.assertEqual(await self.statuses(trade_id, ticket_id), ("COMPLETED", "COMPLETED"))
        self.assertIsNotNone((await self.db.get_trade(trade_id))["completed_at"])
        self.assertIsNotNone((await self.db.get_ticket(ticket_id))["ended_at"])
        self.assertEqual(await self.db.vouch_count(GUILD_ID, POSTER), 1)
        self.assertEqual(await self.db.vouch_count(GUILD_ID, ACCEPTER), 1)

    async def test_target_is_always_the_other_trader(self) -> None:
        _, ticket_id = await make_trade_and_ticket(self.db)
        await self.db.add_vouch(ticket_id, POSTER, 5, "x")
        await self.db.add_vouch(ticket_id, ACCEPTER, 3, "y")
        rows = {(v["voucher_id"], v["target_id"]) for v in await self.db.ticket_vouches(ticket_id)}
        self.assertEqual(rows, {(POSTER, ACCEPTER), (ACCEPTER, POSTER)})

    async def test_one_vouch_is_pending_and_does_not_count(self) -> None:
        trade_id, ticket_id = await make_trade_and_ticket(self.db)
        await self.db.add_vouch(ticket_id, POSTER, 5, "great")
        self.assertEqual(await self.statuses(trade_id, ticket_id), ("IN_TICKET", "ACTIVE"))
        self.assertEqual(await self.db.vouch_count(GUILD_ID, ACCEPTER), 0)

    async def test_vouch_count_ignores_vouches_on_trades_that_are_not_completed(self) -> None:
        """Even if a vouch row were left behind, it can't count until the trade completes."""
        trade_id, ticket_id = await make_trade_and_ticket(self.db)
        await self.db.execute(
            "INSERT INTO vouches (trade_id, ticket_id, guild_id, voucher_id, target_id, rating) "
            "VALUES (?, ?, ?, ?, ?, 5)",
            (trade_id, ticket_id, GUILD_ID, POSTER, ACCEPTER),
        )
        self.assertEqual(await self.db.vouch_count(GUILD_ID, ACCEPTER), 0)
        await self.db.execute("UPDATE trades SET status = 'OPEN' WHERE id = ?", (trade_id,))
        self.assertEqual(await self.db.vouch_count(GUILD_ID, ACCEPTER), 0)

    async def test_outsider_cannot_vouch(self) -> None:
        trade_id, ticket_id = await make_trade_and_ticket(self.db)
        result = await self.db.add_vouch(ticket_id, OUTSIDER, 5, "sneaky")
        self.assertEqual(result.status, "not_trader")
        self.assertEqual(await self.db.ticket_vouches(ticket_id), [])
        self.assertEqual(await self.statuses(trade_id, ticket_id), ("IN_TICKET", "ACTIVE"))

    async def test_outsider_cannot_complete_a_trade_with_one_real_vouch(self) -> None:
        trade_id, ticket_id = await make_trade_and_ticket(self.db)
        await self.db.add_vouch(ticket_id, POSTER, 5, "great")
        await self.db.add_vouch(ticket_id, OUTSIDER, 5, "sneaky")
        self.assertEqual(await self.statuses(trade_id, ticket_id), ("IN_TICKET", "ACTIVE"))
        self.assertEqual(len(await self.db.ticket_vouches(ticket_id)), 1)

    async def test_vouch_on_a_missing_ticket_is_refused(self) -> None:
        self.assertEqual((await self.db.add_vouch(999, POSTER, 5, "x")).status, "ended")

    async def test_double_click_saves_one_vouch(self) -> None:
        trade_id, ticket_id = await make_trade_and_ticket(self.db)
        results = await asyncio.gather(
            *(self.db.add_vouch(ticket_id, POSTER, 5, f"click {n}") for n in range(8))
        )
        self.assertEqual(sorted(r.status for r in results), ["duplicate"] * 7 + ["recorded"])
        self.assertEqual(len(await self.db.ticket_vouches(ticket_id)), 1)
        self.assertEqual(await self.statuses(trade_id, ticket_id), ("IN_TICKET", "ACTIVE"))

    async def test_the_same_person_cannot_vouch_twice_to_complete_a_trade(self) -> None:
        trade_id, ticket_id = await make_trade_and_ticket(self.db)
        await self.db.add_vouch(ticket_id, POSTER, 5, "one")
        again = await self.db.add_vouch(ticket_id, POSTER, 5, "two")
        self.assertEqual(again.status, "duplicate")
        self.assertEqual(await self.statuses(trade_id, ticket_id), ("IN_TICKET", "ACTIVE"))

    async def test_two_simultaneous_vouches_complete_the_trade_exactly_once(self) -> None:
        trade_id, ticket_id = await make_trade_and_ticket(self.db)
        results = await asyncio.gather(
            self.db.add_vouch(ticket_id, POSTER, 5, "a"),
            self.db.add_vouch(ticket_id, ACCEPTER, 5, "b"),
        )
        self.assertEqual(sorted(r.status for r in results), ["completed", "recorded"])
        self.assertEqual(await self.statuses(trade_id, ticket_id), ("COMPLETED", "COMPLETED"))
        self.assertEqual(await self.db.vouch_count(GUILD_ID, POSTER), 1)
        self.assertEqual(await self.db.vouch_count(GUILD_ID, ACCEPTER), 1)

    async def test_rating_outside_1_to_5_is_rejected_and_nothing_is_left_half_done(self) -> None:
        _, ticket_id = await make_trade_and_ticket(self.db)
        for bad in (0, 6, -1):
            with self.assertRaises(sqlite3.IntegrityError):
                await self.db.add_vouch(ticket_id, POSTER, bad, "x")
        self.assertEqual(await self.db.ticket_vouches(ticket_id), [])
        # The failed transactions rolled back; the database is still usable.
        self.assertEqual((await self.db.add_vouch(ticket_id, POSTER, 3, "ok")).status, "recorded")

    async def test_a_failed_completion_rolls_back_the_vouch_that_triggered_it(self) -> None:
        trade_id, ticket_id = await make_trade_and_ticket(self.db)
        await self.db.add_vouch(ticket_id, POSTER, 5, "one")
        # The trade and ticket disagree: something else changed the trade.
        await self.db.execute("UPDATE trades SET status = 'OPEN' WHERE id = ?", (trade_id,))
        with self.assertRaises(RuntimeError):
            await self.db.add_vouch(ticket_id, ACCEPTER, 5, "two")
        self.assertEqual(len(await self.db.ticket_vouches(ticket_id)), 1)
        self.assertEqual((await self.db.get_ticket(ticket_id))["status"], "ACTIVE")


class CancelTest(DbTestCase):
    async def test_cancel_after_one_vouch_discards_it_and_it_never_counts(self) -> None:
        trade_id, ticket_id = await make_trade_and_ticket(self.db)
        await self.db.add_vouch(ticket_id, POSTER, 5, "great")
        self.assertTrue(await self.db.cancel_ticket(ticket_id, reopen=True))

        self.assertEqual(await self.db.ticket_vouches(ticket_id), [])
        self.assertEqual(await self.statuses(trade_id, ticket_id), ("OPEN", "CANCELLED"))
        self.assertEqual(await self.db.vouch_count(GUILD_ID, ACCEPTER), 0)

    async def test_the_other_trader_cannot_vouch_after_the_cancel(self) -> None:
        trade_id, ticket_id = await make_trade_and_ticket(self.db)
        await self.db.add_vouch(ticket_id, POSTER, 5, "great")
        await self.db.cancel_ticket(ticket_id, reopen=True)

        late = await self.db.add_vouch(ticket_id, ACCEPTER, 5, "too late")
        self.assertEqual(late.status, "ended")
        self.assertEqual(await self.db.ticket_vouches(ticket_id), [])
        self.assertEqual(await self.statuses(trade_id, ticket_id), ("OPEN", "CANCELLED"))

    async def test_a_vouch_racing_a_cancel_never_counts(self) -> None:
        for _ in range(10):  # the order is up to the event loop, so try several times
            trade_id, ticket_id = await make_trade_and_ticket(self.db)
            await self.db.add_vouch(ticket_id, POSTER, 5, "first")
            await asyncio.gather(
                self.db.add_vouch(ticket_id, ACCEPTER, 5, "second"),
                self.db.cancel_ticket(ticket_id, reopen=True),
            )
            status, _ = await self.statuses(trade_id, ticket_id)
            # Either the trade completed before the cancel got in, or it was cancelled
            # with every vouch deleted. Never a cancelled trade that still has vouches.
            if status == "COMPLETED":
                self.assertEqual(len(await self.db.ticket_vouches(ticket_id)), 2)
            else:
                self.assertEqual(status, "OPEN")
                self.assertEqual(await self.db.ticket_vouches(ticket_id), [])
            await self.db.execute("DELETE FROM trades WHERE id = ?", (trade_id,))

    async def test_a_reopened_trade_can_be_vouched_again_but_counts_only_once(self) -> None:
        trade_id, ticket_id = await make_trade_and_ticket(self.db)
        await self.db.add_vouch(ticket_id, POSTER, 5, "great")
        await self.db.cancel_ticket(ticket_id, reopen=True)

        second_ticket = await self.db.open_ticket(trade_id, ACCEPTER)
        self.assertIsNotNone(second_ticket)
        self.assertEqual((await self.db.add_vouch(second_ticket, POSTER, 4, "again")).status, "recorded")
        self.assertEqual((await self.db.add_vouch(second_ticket, ACCEPTER, 4, "ok")).status, "completed")
        self.assertEqual(await self.db.vouch_count(GUILD_ID, ACCEPTER), 1)
        self.assertEqual(await self.db.vouch_count(GUILD_ID, POSTER), 1)

    async def test_cancel_cannot_undo_a_completed_trade(self) -> None:
        trade_id, ticket_id = await make_trade_and_ticket(self.db)
        await self.db.add_vouch(ticket_id, POSTER, 5, "a")
        await self.db.add_vouch(ticket_id, ACCEPTER, 5, "b")
        self.assertFalse(await self.db.cancel_ticket(ticket_id, reopen=True))
        self.assertEqual(await self.statuses(trade_id, ticket_id), ("COMPLETED", "COMPLETED"))
        self.assertEqual(await self.db.vouch_count(GUILD_ID, POSTER), 1)


class RestartTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_restart_between_the_two_vouches_loses_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bot.db"

            before = Database(path)
            await before.connect()
            self.addAsyncCleanup(before.close)  # close() is safe to call twice
            trade_id, ticket_id = await make_trade_and_ticket(before)
            self.assertEqual((await before.add_vouch(ticket_id, POSTER, 5, "great")).status, "recorded")
            await before.close()  # the bot stops here

            after = Database(path)  # and starts again
            await after.connect()
            self.addAsyncCleanup(after.close)
            self.assertEqual(len(await after.ticket_vouches(ticket_id)), 1)
            self.assertEqual((await after.get_trade(trade_id))["status"], "IN_TICKET")
            # The first trader can't vouch again after the restart...
            self.assertEqual((await after.add_vouch(ticket_id, POSTER, 5, "again")).status, "duplicate")
            # ...and the second vouch completes the trade.
            done = await after.add_vouch(ticket_id, ACCEPTER, 4, "fine")
            self.assertEqual(done.status, "completed")
            self.assertEqual((await after.get_trade(trade_id))["status"], "COMPLETED")
            self.assertEqual(await after.vouch_count(GUILD_ID, ACCEPTER), 1)
            self.assertEqual(await after.vouch_count(GUILD_ID, POSTER), 1)


class StaffResolveTest(DbTestCase):
    async def test_needs_at_least_one_vouch(self) -> None:
        trade_id, ticket_id = await make_trade_and_ticket(self.db)
        self.assertEqual(await self.db.resolve_ticket(ticket_id), "no_vouches")
        self.assertEqual(await self.statuses(trade_id, ticket_id), ("IN_TICKET", "ACTIVE"))

    async def test_completes_with_one_vouch_and_only_that_vouch_counts(self) -> None:
        trade_id, ticket_id = await make_trade_and_ticket(self.db)
        await self.db.add_vouch(ticket_id, POSTER, 5, "great")
        self.assertEqual(await self.db.resolve_ticket(ticket_id), "completed")

        self.assertEqual(await self.statuses(trade_id, ticket_id), ("COMPLETED", "COMPLETED"))
        self.assertEqual(await self.db.vouch_count(GUILD_ID, ACCEPTER), 1)  # poster vouched for them
        self.assertEqual(await self.db.vouch_count(GUILD_ID, POSTER), 0)  # accepter never vouched

    async def test_the_missing_trader_cannot_vouch_afterwards(self) -> None:
        _, ticket_id = await make_trade_and_ticket(self.db)
        await self.db.add_vouch(ticket_id, POSTER, 5, "great")
        await self.db.resolve_ticket(ticket_id)
        self.assertEqual((await self.db.add_vouch(ticket_id, ACCEPTER, 5, "late")).status, "ended")

    async def test_cannot_resolve_twice_or_after_a_cancel(self) -> None:
        _, ticket_id = await make_trade_and_ticket(self.db)
        await self.db.add_vouch(ticket_id, POSTER, 5, "great")
        self.assertEqual(await self.db.resolve_ticket(ticket_id), "completed")
        self.assertEqual(await self.db.resolve_ticket(ticket_id), "ended")

        _, other_ticket = await make_trade_and_ticket(self.db)
        await self.db.add_vouch(other_ticket, POSTER, 5, "great")
        await self.db.cancel_ticket(other_ticket, reopen=True)
        self.assertEqual(await self.db.resolve_ticket(other_ticket), "ended")

    async def test_resolve_racing_the_second_vouch_completes_once(self) -> None:
        trade_id, ticket_id = await make_trade_and_ticket(self.db)
        await self.db.add_vouch(ticket_id, POSTER, 5, "great")
        outcomes = await asyncio.gather(
            self.db.resolve_ticket(ticket_id),
            self.db.add_vouch(ticket_id, ACCEPTER, 5, "also great"),
        )
        self.assertEqual(await self.statuses(trade_id, ticket_id), ("COMPLETED", "COMPLETED"))
        # Exactly one of them did the completing; the other found it already done.
        completed = [o for o in outcomes if o == "completed" or getattr(o, "status", "") == "completed"]
        self.assertEqual(len(completed), 1)


class MigrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_stage_4_database_gains_the_transcript_column(self) -> None:
        stage_4_schema = SCHEMA.replace(
            ",\n    transcript_saved          INTEGER NOT NULL DEFAULT 0\n"
            "                              CHECK (transcript_saved IN (0, 1))",
            "",
        )
        self.assertNotEqual(stage_4_schema, SCHEMA)  # the replace really removed it
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bot.db"
            raw = sqlite3.connect(path)
            raw.executescript(stage_4_schema)
            raw.execute(
                "INSERT INTO trades (guild_id, poster_id, status, expires_at) "
                "VALUES (1, 10, 'IN_TICKET', 9999999999)"
            )
            raw.execute(
                "INSERT INTO tickets (trade_id, guild_id, channel_id, poster_id, accepter_id) "
                "VALUES (1, 1, 77, 10, 11)"
            )
            raw.commit()
            raw.close()

            db = Database(path)
            await db.connect()
            self.addAsyncCleanup(db.close)
            ticket = await db.get_ticket(1)
            self.assertEqual(ticket["transcript_saved"], 0)
            self.assertEqual((await db.add_vouch(1, 10, 5, "works")).status, "recorded")


if __name__ == "__main__":
    unittest.main()
