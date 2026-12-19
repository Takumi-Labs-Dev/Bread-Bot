"""The token is Bread's only environment setting; everything else is stored per server."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, PropertyMock, patch

import discord

import bot as bot_module
import config
from config import GuildSettings
from database import Database

FULL = {
    "trade_category_id": "1",
    "panel_channel_id": "2",
    "trade_channel_id": "3",
    "ticket_category_id": "4",
    "staff_role_id": "5",
    "log_channel_id": "6",
}


class LoadConfig(unittest.TestCase):
    def test_the_token_is_enough(self) -> None:
        with patch.dict(os.environ, {"DISCORD_TOKEN": " abc.def.ghi "}, clear=True), patch(
            "config.load_dotenv"
        ):
            self.assertEqual(config.load_config().discord_token, "abc.def.ghi")

    def test_old_server_variables_are_ignored(self) -> None:
        old = {"DISCORD_TOKEN": "t", "GUILD_ID": "oops", "STAFF_ROLE_ID": "x"}
        with patch.dict(os.environ, old, clear=True), patch("config.load_dotenv"):
            self.assertEqual(config.load_config().discord_token, "t")

    def test_a_missing_token_is_a_clear_error(self) -> None:
        with patch.dict(os.environ, {}, clear=True), patch("config.load_dotenv"):
            with self.assertRaisesRegex(config.ConfigError, "DISCORD_TOKEN is missing"):
                config.load_config()

    def test_the_token_never_appears_in_a_repr(self) -> None:
        self.assertNotIn("secret", repr(config.Config(discord_token="secret")))


class GuildSettingsTest(unittest.TestCase):
    def test_all_six_ids_make_a_setup(self) -> None:
        settings = GuildSettings.from_values(9, FULL)
        self.assertEqual(settings.trade_channel_id, 3)
        self.assertEqual(settings.guild_id, 9)

    def test_a_half_finished_or_damaged_setup_is_not_used(self) -> None:
        for broken in (
            {k: v for k, v in FULL.items() if k != "log_channel_id"},
            {**FULL, "staff_role_id": "not a number"},
            {},
        ):
            self.assertIsNone(GuildSettings.from_values(9, broken))

    def test_extra_keys_such_as_the_banner_are_ignored(self) -> None:
        self.assertIsNotNone(
            GuildSettings.from_values(9, {**FULL, "banner_url": "https://x", "panel_message_id": "7"})
        )


class Invite(unittest.TestCase):
    def test_the_invite_asks_for_exactly_the_documented_permissions(self) -> None:
        self.assertEqual(bot_module.INVITE_PERMISSIONS.value, 268553232)

    def test_the_invite_link_has_both_scopes(self) -> None:
        bot = bot_module.Bread(config.Config(discord_token="t"))
        with patch.object(type(bot), "user", new_callable=PropertyMock, return_value=type("U", (), {"id": 123})()):
            url = bot.invite_url()
        self.assertIn("client_id=123", url)
        self.assertIn("permissions=268553232", url)
        self.assertIn("scope=bot+applications.commands", url)


class ExpiredInteraction(unittest.IsolatedAsyncioTestCase):
    async def test_a_late_answer_is_one_quiet_warning_not_a_traceback(self) -> None:
        from types import SimpleNamespace

        bot = bot_module.Bread(config.Config(discord_token="t"))
        late = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"),
            {"code": 10062, "message": "Unknown interaction"},
        )
        error = discord.app_commands.CommandInvokeError(SimpleNamespace(name="start"), late)
        interaction = SimpleNamespace(response=SimpleNamespace(is_done=lambda: False, send_message=AsyncMock()))
        with self.assertLogs("bread", level="WARNING") as logs:
            await bot.on_app_command_error(interaction, error)
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(logs.records[0].levelname, "WARNING")
        self.assertIsNone(logs.records[0].exc_info)
        interaction.response.send_message.assert_not_awaited()

    async def test_other_missing_things_are_still_errors(self) -> None:
        other = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), {"code": 10003, "message": "Unknown Channel"}
        )
        self.assertFalse(bot_module.is_expired_interaction(other))
        self.assertFalse(bot_module.is_expired_interaction(RuntimeError("x")))


class BotSettings(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "bot.db"

    async def make_bot(self):
        bot = bot_module.Bread(config.Config(discord_token="t"))
        bot.db = Database(self.path)
        await bot.db.connect()
        self.addAsyncCleanup(bot.db.close)
        return bot

    async def test_each_server_keeps_its_own_setup(self) -> None:
        bot = await self.make_bot()
        for guild_id in (10, 20):
            await bot.save_settings(GuildSettings.from_values(guild_id, {k: str(guild_id + int(v)) for k, v in FULL.items()}))
        again = await self.make_bot()
        await again.load_settings()
        self.assertEqual(again.settings_for(10).trade_channel_id, 13)
        self.assertEqual(again.settings_for(20).trade_channel_id, 23)
        self.assertIsNone(again.settings_for(30))
        self.assertIsNone(again.settings_for(None))

    async def test_old_server_only_commands_are_cleared_once_per_server(self) -> None:
        bot = await self.make_bot()
        guilds = [type("G", (), {"id": 1})(), type("G", (), {"id": 2})()]
        with patch.object(type(bot), "guilds", new_callable=PropertyMock, return_value=guilds), patch.object(
            bot.tree, "sync", new=AsyncMock()
        ) as sync:
            await bot.clear_old_guild_commands()
            self.assertEqual(sync.await_count, 2)
            await bot.clear_old_guild_commands()
            self.assertEqual(sync.await_count, 2, "already done, not repeated")


if __name__ == "__main__":
    unittest.main()
