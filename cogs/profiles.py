"""Member profiles and the leaderboard."""

from discord.ext import commands


class Profiles(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Profiles(bot))
