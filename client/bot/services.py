import logging

from discord.ext import commands

from bot.config import discord_diagnostics_allowed
from bot.lms import query_with_tools
from bot.utilities import split_message

logger = logging.getLogger(__name__)


def owner_only():
    """Restrict a command to the configured owner (OWNER_DISCORD_ID).
    Left open when no owner is configured."""

    async def predicate(ctx):
        return discord_diagnostics_allowed(ctx.author.id)

    return commands.check(predicate)


class ServicesCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.command(name="services", aliases=["svc", "containers", "docker"])
    @commands.cooldown(3, 30.0, commands.BucketType.user)
    @owner_only()
    async def services(self, ctx, *, message: str = ""):
        """Ask about service/container status, e.g. !services how is ymir doing"""
        query = message.strip() or "How are my services doing? Summarize the status of each host."
        try:
            results = await query_with_tools(query, allow_diagnostics=True)
        except Exception as e:
            logger.error("services.failed error=%s", type(e).__name__)
            await ctx.send("Service check failed — LM Studio may be down.")
            return
        for msg in split_message(results):
            await ctx.send(msg)


async def setup(bot):
    await bot.add_cog(ServicesCog(bot))
    logger.info("Services Cog loaded successfully.")
