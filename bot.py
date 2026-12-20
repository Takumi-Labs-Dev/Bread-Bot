"""Entry point for Bread, a Discord trading bot."""

import logging
import sys

import discord
from discord import app_commands
from discord.ext import commands

import branding
import config as config_module
from config import GuildSettings
from database import Database

log = logging.getLogger("bread")

LEGACY_COMMANDS_SETTING = "legacy_commands_cleared"

# What Bread needs in a server. /setup start checks the ones it uses to build things.
INVITE_PERMISSIONS = discord.Permissions(
    view_channel=True,
    send_messages=True,
    embed_links=True,
    attach_files=True,
    read_message_history=True,
    manage_channels=True,
    manage_roles=True,
)

COGS = (
    "cogs.admin",
    "cogs.trades",
    "cogs.tickets",
    "cogs.profiles",
    "cogs.extras",
)


def is_expired_interaction(error: Exception) -> bool:
    """True for Discord's 'Unknown interaction' (10062): the 3 second window had passed."""
    original = getattr(error, "original", error)
    return isinstance(original, discord.NotFound) and original.code == 10062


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
        # Every server's setup, loaded at startup and kept current by /setup start.
        self.guild_settings: dict[int, GuildSettings] = {}
        self.tree.on_error = self.on_app_command_error

    def invite_url(self) -> str:
        """The link anyone can use to add Bread to their server."""
        return discord.utils.oauth_url(
            self.user.id,
            permissions=INVITE_PERMISSIONS,
            scopes=("bot", "applications.commands"),
        )

    def settings_for(self, guild_id: int | None) -> GuildSettings | None:
        """Where Bread lives in this server, or None if /setup start hasn't been run."""
        return self.guild_settings.get(guild_id) if guild_id else None

    async def save_settings(self, settings: GuildSettings) -> None:
        values = {key: str(getattr(settings, key)) for key in config_module.SETTING_KEYS}
        await self.db.set_settings(settings.guild_id, values)
        self.guild_settings[settings.guild_id] = settings

    async def load_settings(self) -> None:
        self.guild_settings.clear()
        for guild_id, values in (await self.db.all_settings()).items():
            settings = GuildSettings.from_values(guild_id, values)
            if settings is not None:
                self.guild_settings[guild_id] = settings
        log.info("Loaded settings for %d server(s)", len(self.guild_settings))

    def log_channel_for(self, guild_id: int) -> discord.TextChannel | None:
        settings = self.settings_for(guild_id)
        channel = self.get_channel(settings.log_channel_id) if settings else None
        return channel if isinstance(channel, discord.TextChannel) else None

    async def setup_hook(self) -> None:
        await self.db.connect()
        log.info("Database ready at %s", self.db.path)
        await self.load_settings()

        # Each cog registers its own DynamicItems in its setup() function.
        for cog in COGS:
            await self.load_extension(cog)
            log.info("Loaded %s", cog)

        await self.sync_emoji()
        # Global commands: every server that invites Bread gets them.
        synced = await self.tree.sync()
        log.info("Synced %d global command(s)", len(synced))

    async def sync_emoji(self) -> None:
        """Upload Bread's pixel emoji as application emoji, which work in every server.

        Anything missing is uploaded; what already exists is reused. On any failure the
        plain Unicode stand-ins are used, so the bot still looks right, just less cozy."""
        found: dict[str, str] = {}
        try:
            existing = {e.name: e for e in await self.fetch_application_emojis()}
            for key, path in branding.emoji_files().items():
                name = f"{branding.EMOJI_PREFIX}{key}"
                emoji = existing.get(name)
                if emoji is None:
                    emoji = await self.create_application_emoji(name=name, image=path.read_bytes())
                found[key] = str(emoji)
        except (discord.HTTPException, OSError):
            log.warning("Could not set up Bread's custom emoji; using plain ones", exc_info=True)
        branding.use_custom_emoji(found)
        log.info("Custom emoji ready: %d of %d", len(found), len(branding.FALLBACK_EMOJI))

    async def clear_old_guild_commands(self) -> None:
        """Earlier versions synced their commands to a single server. Remove those once per
        server, or members there would see every command twice (global plus server)."""
        for guild in list(self.guilds):
            if await self.db.get_setting(guild.id, LEGACY_COMMANDS_SETTING):
                continue
            try:
                self.tree.clear_commands(guild=guild)
                await self.tree.sync(guild=guild)
            except discord.HTTPException:
                log.warning("Could not clear old commands in guild %s", guild.id, exc_info=True)
                continue
            await self.db.set_setting(guild.id, LEGACY_COMMANDS_SETTING, "1")

    async def on_ready(self) -> None:
        await self.clear_old_guild_commands()
        if self.user is not None:
            log.info("Invite link: %s", self.invite_url())
        log.info(
            "Bread is online as %s (ID %s) in %d server(s)",
            self.user,
            self.user.id if self.user else "?",
            len(self.guilds),
        )

    async def on_guild_join(self, guild: discord.Guild) -> None:
        """Tell the new server how to finish setting Bread up."""
        log.info("Joined %s (%s)", guild.name, guild.id)
        # A server that joins now never had server-only commands to clear.
        await self.db.set_setting(guild.id, LEGACY_COMMANDS_SETTING, "1")
        if self.settings_for(guild.id) is not None:
            return
        channel = guild.system_channel
        if channel is None or not channel.permissions_for(guild.me).send_messages:
            return
        embed = discord.Embed(
            title="🍞 Thanks for adding Bread!",
            description=(
                "Bread runs safe, ticket-based trading for your members.\n\n"
                "**One step left:** an administrator runs **`/setup start`**. "
                "Bread then builds the trading categories, channels and staff role by itself."
            ),
            color=branding.COLOR,
        )
        embed.set_footer(text=branding.FOOTER)
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            log.info("Could not post the welcome message in %s", guild.id)

    async def on_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        if isinstance(error, app_commands.CommandOnCooldown):
            message = f"Slow down a bit. Try again in {error.retry_after:.0f}s."
        elif isinstance(error, app_commands.CheckFailure):
            message = "You don't have permission to use this."
        elif is_expired_interaction(error):
            # Nobody is left to answer: Discord closed the command before Bread replied.
            log.warning(
                "A command expired before Bread could answer (Discord error 10062). "
                "Bread has 3 seconds to respond, so the host's connection or CPU was too slow."
            )
            return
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
