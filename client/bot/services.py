import logging

from discord.ext import commands

from bot.config import OWNER_DISCORD_ID
from bot.lms import query_with_tools
from bot.utilities import split_message

logger = logging.getLogger(__name__)


def owner_only():
    """Restrict a command to the configured owner (OWNER_DISCORD_ID).
    Left open when no owner is configured."""

    async def predicate(ctx):
        if not OWNER_DISCORD_ID:
            logger.warning("services: OWNER_DISCORD_ID unset; allowing %s", ctx.author)
            return True
        return str(ctx.author.id) == OWNER_DISCORD_ID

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
            results = await query_with_tools(query)
        except Exception:
            logger.exception("services command failed")
            await ctx.send("Service check failed — LM Studio may be down.")
            return
        for msg in split_message(results):
            await ctx.send(msg)


async def setup(bot):
    await bot.add_cog(ServicesCog(bot))
    logger.info("Services Cog loaded successfully.")
