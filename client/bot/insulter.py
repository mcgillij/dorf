import logging

import discord
from discord import app_commands
from discord.ext import commands

from bot.constants import INSULT_DB
from bot.lms import qa_insult
from bot.migrations import INSULT_DB_MIGRATIONS
from bot.scheduled_base import ScheduledTaskCog
from bot.slash import maybe_defer
from bot.utilities import split_message

logger = logging.getLogger(__name__)

TARGET_MAX_LENGTH = 100


class Insulter(ScheduledTaskCog):
    DB_NAME = "insult.db"
    MIGRATIONS = INSULT_DB_MIGRATIONS

    def __init__(self, bot):
        super().__init__(bot, INSULT_DB)

    async def task_messages(self, user_id, task_name):
        result = await qa_insult()
        for chunk in split_message(f"<@{user_id}>: {result}"):
            yield {"content": chunk}

    @commands.hybrid_command(
        name="insult",
        aliases=["burn"],
        description="Get a QA-themed burn, optionally aimed at a target.",
    )
    @app_commands.describe(target="optional target")
    @commands.cooldown(3, 30.0, commands.BucketType.user)
    async def insult(self, ctx, *, target: str = ""):
        """Get a QA-themed burn, optionally aimed at a target.

        Example: `#insult QA team`
        """
        await maybe_defer(ctx)
        target_text = discord.utils.escape_mentions(
            " ".join(target.split())[:TARGET_MAX_LENGTH]
        )
        try:
            result = await qa_insult()
        except Exception as exc:
            logger.error("insult.failed error=%s", type(exc).__name__)
            await ctx.send("Couldn't come up with a burn right now. Try again later.")
            return

        result = (result or "").strip()
        if not result:
            logger.warning("insult.empty_response")
            await ctx.send("Couldn't come up with a burn right now. Try again later.")
            return

        requester = getattr(ctx.author, "mention", None) or f"<@{ctx.author.id}>"
        burn = discord.utils.escape_mentions(result)
        if target_text:
            message = f"{requester} → {target_text}: {burn}"
        else:
            message = f"{requester}: {burn}"

        chunks = split_message(message)
        logger.info("insult.generated chunks=%d has_target=%s", len(chunks), bool(target_text))
        for chunk in chunks:
            await ctx.send(chunk)

    @commands.hybrid_command(
        name="qa_add_task",
        description="Add a QA task with an interval in minutes.",
    )
    async def add_task_command(self, ctx, task_name: str, interval: int):
        """Add a QA task with an interval in minutes.

        Example: `#qa_add_task burns 30`
        """
        await self.schedule(ctx, task_name, interval)

    @commands.hybrid_command(
        name="qa_remove_task",
        description="Remove a scheduled QA task by ID.",
    )
    async def remove_task_command(self, ctx, task_id: int):
        """Remove a scheduled QA task by ID.

        Example: `#qa_remove_task 2`
        """
        await self.remove_schedule(ctx, task_id)

    @commands.hybrid_command(
        name="qa_list_tasks",
        description="List your scheduled QA tasks with status, next run, and target.",
    )
    async def list_tasks_command(self, ctx):
        """List your scheduled QA tasks with status, next run, and target.

        Example: `#qa_list_tasks`
        """
        await self.show_schedules(ctx)


async def setup(bot):
    await bot.add_cog(Insulter(bot))
    logger.info("Insulter cog loaded.")
