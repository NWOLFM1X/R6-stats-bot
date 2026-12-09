import traceback

import discord
from discord.ext import commands


class Events(commands.Cog):
    def __init__(self, bot: discord.Bot):
        self.bot = bot

    @commands.Cog.listener()
    async def on_application_command_error(
        self,
        ctx: discord.ApplicationContext,
        error: discord.ApplicationCommandError,
    ):
        original = getattr(error, "original", error)

        if isinstance(original, discord.CheckFailure):
            message = "You do not have permission to use this command."
        else:
            traceback.print_exception(
                type(original),
                original,
                original.__traceback__,
            )
            message = (
                "The command failed unexpectedly. Please try again later."
            )

        if ctx.interaction.response.is_done():
            await ctx.followup.send(message, ephemeral=True)
        else:
            await ctx.respond(message, ephemeral=True)


def setup(bot: discord.Bot):
    bot.add_cog(Events(bot))
