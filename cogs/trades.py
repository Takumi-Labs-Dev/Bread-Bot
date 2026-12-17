"""Trade creation and trade posts."""

from discord.ext import commands


class Trades(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Trades(bot))
