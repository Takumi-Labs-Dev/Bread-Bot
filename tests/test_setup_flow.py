"""/setup start and everything that follows from it, end to end against the fake Discord.

Bread is a global bot: its only setting is the token, and each server's channels live in
the database. These tests start from a server where nobody has run /setup yet.
"""

from types import SimpleNamespace

import discord

import branding
from tests.e2e_support import PANEL_CHANNEL_ID, World  # noqa: F401  (documents the fixture)
from tests.support import ACCEPTER, GUILD_ID, OUTSIDER, POSTER, STAFF
from tests.test_e2e_flow import E2EBase

ADMIN = 120
MANAGER = 121  # has Manage Server but isn't an administrator


class Fresh(E2EBase):
    configured = False

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.admin = self.world.add_member(ADMIN, admin=True)
        self.manager = self.world.add_member(MANAGER, manager=True)

    async def setup_server(self, **kwargs):
        i = await self.run_command(self.admin, "setup", "start", **kwargs)
        return i

    def channel_id(self, field: str):
        return self.world.channels[getattr(self.world.bot.settings_for(GUILD_ID), field)]

    def trade_post_channel(self):
        return self.channel_id("trade_channel_id")

    def made(self, kind: str):
        return [m for m in self.world.guild.made if m.kind == kind]

    def by_name(self, name: str):
        return next(m.obj for m in self.world.guild.made if m.obj.name == name)

    # -- nothing is configured yet

    async def test_a_fresh_server_has_no_settings_and_says_so(self) -> None:
        w = self.world
        self.assertIsNone(w.bot.settings_for(GUILD_ID))
        i = await self.run_command(self.admin, "setup", "panel")
        self.assertIn("/setup start", i.said)
        # A Create Trade button from some other time can't be used before setup either.
        old_panel = discord.ui.View(timeout=None)
        old_panel.add_item(discord.ui.Button(label="Create Trade", custom_id="bread:create_trade"))
        message = await w.panel_channel.send(view=old_panel)
        i = await w.press(message, "Create Trade", self.poster)
        self.assertIn("/setup start", i.said)
        self.assertEqual(len(w.sent), 1, "only the stand-in panel was sent")

    async def test_only_managers_can_run_setup(self) -> None:
        for who in (self.poster, self.staff):
            i = await self.run_command(who, "setup", "start")
            self.assertIn("permission", i.said, f"user {who.id}")
        self.assertEqual(self.world.guild.made, [])
        self.assertIsNone(self.world.bot.settings_for(GUILD_ID))
        await self.run_command(self.manager, "setup", "start")  # Manage Server is enough
        self.assertIsNotNone(self.world.bot.settings_for(GUILD_ID))

    # -- the build

    async def test_start_builds_both_categories_the_channels_and_the_staff_role(self) -> None:
        i = await self.setup_server()
        self.assertEqual(self.world.errors.records, [])
        self.assertEqual(
            [m.obj.name for m in self.world.guild.made],
            ["Bread Staff", "🍞 Trading", "trade-panel", "trades", "🎫 Trade Tickets", "bread-logs"],
        )
        settings = self.world.bot.settings_for(GUILD_ID)
        self.assertEqual(settings.staff_role_id, self.by_name("Bread Staff").id)
        self.assertEqual(settings.trade_category_id, self.by_name("🍞 Trading").id)
        self.assertEqual(settings.panel_channel_id, self.by_name("trade-panel").id)
        self.assertEqual(settings.trade_channel_id, self.by_name("trades").id)
        self.assertEqual(settings.ticket_category_id, self.by_name("🎫 Trade Tickets").id)
        self.assertEqual(settings.log_channel_id, self.by_name("bread-logs").id)

        # Category A holds the panel and the trade channel; category B holds the log.
        self.assertIs(self.made("channel")[0].category, self.by_name("🍞 Trading"))
        self.assertIs(self.made("channel")[1].category, self.by_name("🍞 Trading"))
        self.assertIs(self.made("channel")[2].category, self.by_name("🎫 Trade Tickets"))
        self.assertTrue(self.by_name("Bread Staff").mentionable)

        summary = i.responses[-1].embed
        self.assertIn("Bread is ready", summary.title)
        self.assertIn(settings.staff_role_id.__str__(), "".join(f.value for f in summary.fields))

    async def test_members_can_read_the_trade_channels_but_not_write_in_them(self) -> None:
        await self.setup_server()
        everyone = self.world.guild.default_role
        for name in ("trade-panel", "trades"):
            overwrite = next(m for m in self.made("channel") if m.obj.name == name).overwrites[everyone]
            self.assertTrue(overwrite.view_channel, name)
            self.assertIs(overwrite.send_messages, False, name)
            self.assertIs(overwrite.create_public_threads, False, name)

    async def test_the_log_channel_and_ticket_category_are_private_to_staff(self) -> None:
        await self.setup_server()
        everyone, staff = self.world.guild.default_role, self.by_name("Bread Staff")
        category = self.made("category")[1]
        log_channel = next(m for m in self.made("channel") if m.obj.name == "bread-logs")
        for made in (category, log_channel):
            self.assertIs(made.overwrites[everyone].view_channel, False)
            self.assertTrue(made.overwrites[staff].view_channel)
            self.assertTrue(made.overwrites[self.world.guild.me].view_channel)

    async def test_the_panel_is_posted_with_its_own_banner_in_the_panel_channel(self) -> None:
        await self.setup_server()
        panel_channel = self.by_name("trade-panel")
        self.assertEqual(len(panel_channel.messages), 1)
        panel = panel_channel.messages[0]
        self.assertEqual(panel.files, [branding.PANEL_BANNER])
        self.assertEqual(panel.embed.image.url, f"attachment://{branding.PANEL_BANNER}")
        self.assertEqual(panel.labels, ["Create Trade"])
        self.assertIn("🔄 How it works", [f.name for f in panel.embed.fields])
        self.assertEqual(self.by_name("trades").messages, [])

    async def test_setup_by_a_bot_without_permissions_builds_nothing(self) -> None:
        self.world.guild.me.guild_permissions.manage_channels = False
        i = await self.setup_server()
        self.assertIn("Manage Channels", i.said)
        self.assertEqual(self.world.guild.made, [])
        self.assertIsNone(self.world.bot.settings_for(GUILD_ID))

    async def test_an_existing_role_can_be_chosen_as_staff(self) -> None:
        role = await self.world.guild.create_role(name="Mods")
        self.world.guild.made.clear()
        await self.setup_server(staff_role=role)
        self.assertEqual(self.world.bot.settings_for(GUILD_ID).staff_role_id, role.id)
        self.assertEqual(self.made("role"), [], "no second staff role was created")

    # -- using Bread after setup

    async def trade_through_the_new_channels(self):
        """Post a trade from the new panel and accept it."""
        w = self.world
        self.panel = self.channel_id("panel_channel_id").messages[-1]
        post = await self.build_trade(self.poster)
        return post

    async def test_trades_and_tickets_use_the_channels_setup_built(self) -> None:
        w = self.world
        await self.setup_server()
        settings = w.bot.settings_for(GUILD_ID)
        post = await self.trade_through_the_new_channels()

        self.assertIs(post.channel, self.by_name("trades"))
        self.assertEqual(post.files, [branding.TRADE_BANNER])
        self.assertEqual(post.embed.image.url, f"attachment://{branding.TRADE_BANNER}")
        self.assertEqual((await w.db.get_trade(1))["channel_id"], settings.trade_channel_id)

        i, channel = await self.accept(post, self.accepter)
        self.assertIn("Ticket created", i.said)
        self.assertIs(w.guild.created[-1].category, self.by_name("🎫 Trade Tickets"))
        ticket_message = channel.messages[0]
        self.assertEqual(ticket_message.files, [branding.TICKET_BANNER])
        # The trade post was edited (status, buttons) and still shows its banner.
        self.assertEqual(post.embed.image.url, f"attachment://{branding.TRADE_BANNER}")
        self.assertIn("In a ticket", post.embed.description)
        # The ticket's staff access is the role setup created.
        self.assertIn(self.by_name("Bread Staff"), w.guild.created[-1].overwrites)

    async def test_a_trade_post_is_one_clean_embed_with_nothing_floating_above_it(self) -> None:
        await self.setup_server()
        post = await self.trade_through_the_new_channels()
        self.assertEqual(post.files, [branding.TRADE_BANNER], "only the banner the embed shows")
        self.assertIsNone(post.embed.thumbnail.url)
        _, channel = await self.accept(post, self.accepter)
        ticket_message = channel.messages[0]
        await self.vouch(ticket_message, self.poster, "5", "great")
        await self.vouch(ticket_message, self.accepter, "5", "great")
        self.assertIn("Completed", post.embed.description)
        self.assertEqual(post.embed.image.url, f"attachment://{branding.TRADE_BANNER}")

    async def test_the_trade_embed_is_a_three_by_two_grid_with_the_note_underneath(self) -> None:
        await self.setup_server()
        post = await self.trade_through_the_new_channels()
        fields = post.embed.fields
        self.assertEqual([f.inline for f in fields[:6]], [True] * 6)
        self.assertEqual(
            [f.name.split(" ", 1)[1] for f in fields[:6]],
            ["Offering", "Wants in return", "Trader", "Reputation", "Expires", "Listed"],
        )
        if len(fields) > 6:
            self.assertFalse(fields[6].inline)
            self.assertEqual(len(fields), 7)

    async def test_the_panel_has_three_even_columns_under_the_full_width_steps(self) -> None:
        await self.setup_server()
        embed = self.by_name("trade-panel").messages[0].embed
        steps, *columns = embed.fields
        self.assertFalse(steps.inline)
        self.assertEqual(len(columns), 3)
        self.assertTrue(all(c.inline for c in columns))
        self.assertEqual({len(c.value.splitlines()) for c in columns}, {3}, "columns stay level")

    async def test_renaming_and_moving_channels_changes_nothing(self) -> None:
        w = self.world
        await self.setup_server()
        for made in w.guild.made:
            made.obj.name = f"renamed-{made.obj.id}"  # and any new category: still found by ID
        post = await self.trade_through_the_new_channels()
        i, channel = await self.accept(post, self.accepter)
        self.assertIn("Ticket created", i.said)
        self.assertEqual(w.errors.records, [])

    async def test_settings_survive_a_restart(self) -> None:
        w = self.world
        await self.setup_server()
        before = w.bot.settings_for(GUILD_ID)
        post_panel = self.by_name("trade-panel").messages[-1]
        await w.restart()
        self.assertEqual(w.bot.settings_for(GUILD_ID), before)
        self.panel = post_panel
        post = await self.build_trade(self.poster)
        self.assertIs(post.channel, self.by_name("trades"))
        i, _ = await self.accept(post, self.accepter)
        self.assertIn("Ticket created", i.said)

    # -- running it again

    async def test_running_setup_again_changes_nothing_and_keeps_one_panel(self) -> None:
        await self.setup_server()
        first = self.world.bot.settings_for(GUILD_ID)
        count = len(self.world.guild.made)
        i = await self.setup_server()
        self.assertEqual(len(self.world.guild.made), count, "nothing was created twice")
        self.assertEqual(self.world.bot.settings_for(GUILD_ID), first)
        self.assertEqual(len(self.by_name("trade-panel").messages), 1, "the old panel was replaced")
        self.assertIn("Kept", "".join(f.value for f in i.responses[-1].embed.fields))

    async def test_a_deleted_channel_is_rebuilt_and_the_rest_is_kept(self) -> None:
        w = self.world
        await self.setup_server()
        old = w.bot.settings_for(GUILD_ID)
        await self.by_name("trades").delete()
        await self.setup_server()
        new = w.bot.settings_for(GUILD_ID)
        self.assertNotEqual(new.trade_channel_id, old.trade_channel_id)
        for field in ("trade_category_id", "panel_channel_id", "ticket_category_id",
                      "staff_role_id", "log_channel_id"):
            self.assertEqual(getattr(new, field), getattr(old, field), field)
        self.assertEqual(len(self.made("channel")), 4, "exactly one channel was added")

    async def test_a_setup_that_fails_halfway_resumes_where_it_stopped(self) -> None:
        w = self.world
        w.guild.fail_channel_creation = forbidden_error()
        i = await self.setup_server()
        self.assertIn("pick up where I stopped", i.said)
        self.assertIsNone(w.bot.settings_for(GUILD_ID), "an incomplete setup isn't used")
        made = [m.obj.name for m in w.guild.made]
        self.assertEqual(made, ["Bread Staff", "🍞 Trading"])
        await self.setup_server()
        self.assertEqual(
            [m.obj.name for m in w.guild.made],
            ["Bread Staff", "🍞 Trading", "trade-panel", "trades", "🎫 Trade Tickets", "bread-logs"],
            "the role and category from the first try were reused",
        )
        self.assertIsNotNone(w.bot.settings_for(GUILD_ID))

    async def test_losing_a_channel_after_setup_gives_a_clear_message(self) -> None:
        w = self.world
        await self.setup_server()
        self.panel = self.by_name("trade-panel").messages[-1]
        self.expected_errors.append("Guild 1 has no usable trade channel")
        await self.by_name("trades").delete()
        i = await w.press(self.panel, "Create Trade", self.poster)
        builder = i.response.view
        for item in (("Gold bar", "3"), ("Bread", "5")):
            modal = (await w.click(builder, self.poster, "Type manually")).response.modal
            await w.submit(modal, self.poster, Item_name=item[0], Quantity=item[1])
            await w.click(builder, self.poster, "Next")
        await w.click(builder, self.poster, "Skip")
        done = await w.click(builder, self.poster, "Post")
        self.assertIn("/setup start", done.said)

    # -- the banner override

    async def test_a_custom_banner_replaces_the_bundled_one_and_default_restores_it(self) -> None:
        w = self.world
        await self.setup_server()
        url = "https://example.com/banner.png"
        await self.run_command(self.admin, "setup", "banner", url=url)
        self.panel = self.by_name("trade-panel").messages[-1]
        post = await self.build_trade(self.poster)
        self.assertEqual(post.files, [])
        self.assertEqual(post.embed.image.url, url)
        await self.run_command(self.admin, "setup", "banner", url="default")
        post2 = await self.build_trade(self.accepter)
        self.assertEqual(post2.files, [branding.TRADE_BANNER])

    # -- the artwork

    def test_the_bundled_banners_exist_and_are_small_enough_to_attach_to_every_post(self) -> None:
        for name in branding.BANNERS:
            path = branding.ASSET_DIR / name
            self.assertTrue(path.is_file(), name)
            self.assertLess(path.stat().st_size, 400_000, f"{name} is sent with every post")


def forbidden_error() -> discord.Forbidden:
    return discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "missing permissions")
