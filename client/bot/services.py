import asyncio
import logging

from discord.ext import commands

from bot import preferences
from bot.config import discord_diagnostics_allowed
from bot.lms import query_with_tools
from bot.slash import maybe_defer
from bot.tools.context import from_discord_ctx, use_tool_context
from bot.utilities import split_message

logger = logging.getLogger(__name__)


def owner_only():
    """Require the Discord user named in OWNER_DISCORD_ID."""

    async def predicate(ctx):
        return discord_diagnostics_allowed(ctx.author.id)

    return commands.check(predicate)


class ServicesCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_command(
        name="services",
        aliases=["svc", "containers", "docker"],
        description="Owner: ask about service and container status.",
    )
    @commands.cooldown(3, 30.0, commands.BucketType.user)
    @owner_only()
    async def services(self, ctx, *, message: str = ""):
        """Ask about service/container status, e.g. !services how is ymir doing"""
        await maybe_defer(ctx)
        query = message.strip() or "How are my services doing? Summarize the status of each host."
        user_preferences = None
        try:
            async with asyncio.timeout(2.0):
                user_preferences = await asyncio.to_thread(
                    preferences.get_preferences, ctx.author.id
                )
        except Exception as e:
            logger.warning("services.preferences_failed error=%s", type(e).__name__)
        tool_context = from_discord_ctx(
            ctx, getattr(self.bot, "persona", None), user_preferences
        )
        try:
            with use_tool_context(tool_context):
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
