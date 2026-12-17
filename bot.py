"""Entry point for Bread, a Discord trading bot."""

import logging
import sys

import discord
from discord import app_commands
from discord.ext import commands

import config as config_module
from database import Database

log = logging.getLogger("bread")

COGS = (
    "cogs.admin",
    "cogs.trades",
    "cogs.tickets",
    "cogs.profiles",
    "cogs.extras",
)


class Bread(commands.Bot):
    def __init__(self, config: config_module.Config) -> None:
        intents = discord.Intents.default()
        intents.members = True
        intents.message_content = True
        super().__init__(
            command_prefix=commands.when_mentioned,
            help_command=None,
            intents=intents,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.config = config
        self.db = Database(config_module.DATABASE_PATH)
        self.tree.on_error = self.on_app_command_error

    async def setup_hook(self) -> None:
        await self.db.connect()
        log.info("Database ready at %s", self.db.path)

        # Each cog registers its own DynamicItems in its setup() function.
        for cog in COGS:
            await self.load_extension(cog)
            log.info("Loaded %s", cog)

        guild = discord.Object(id=self.config.guild_id)
        self.tree.copy_global_to(guild=guild)
        synced = await self.tree.sync(guild=guild)
        log.info("Synced %d command(s) to guild %s", len(synced), guild.id)

    async def on_ready(self) -> None:
        log.info("Bread is online as %s (ID %s)", self.user, self.user.id if self.user else "?")

    async def on_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        if isinstance(error, app_commands.CommandOnCooldown):
            message = f"Slow down a bit. Try again in {error.retry_after:.0f}s."
        elif isinstance(error, app_commands.CheckFailure):
            message = "You don't have permission to use this."
        else:
            log.error("Unhandled app command error", exc_info=error)
            message = "Something went wrong. Please try again in a moment."

        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            log.warning("Could not deliver error message to user", exc_info=True)

    async def close(self) -> None:
        try:
            await super().close()
        finally:
            await self.db.close()


def main() -> None:
    discord.utils.setup_logging(root=True)
    try:
        config = config_module.load_config()
    except config_module.ConfigError as exc:
        log.critical("%s", exc)
        sys.exit(1)

    try:
        Bread(config).run(config.discord_token, log_handler=None)
    except discord.LoginFailure:
        log.critical("Discord rejected DISCORD_TOKEN. Check the token in .env.")
        sys.exit(1)
    except discord.PrivilegedIntentsRequired:
        log.critical(
            "Enable the Server Members and Message Content intents for Bread "
            "in the Discord Developer Portal (Bot > Privileged Gateway Intents)."
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
