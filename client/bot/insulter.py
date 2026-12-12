import logging

from discord.ext import commands

from bot.constants import INSULT_DB
from bot.lms import qa_insult
from bot.scheduled_base import ScheduledTaskCog
from bot.utilities import split_message

logger = logging.getLogger(__name__)


class Insulter(ScheduledTaskCog):
    def __init__(self, bot):
        super().__init__(bot, INSULT_DB)

    def _initialize_extra_tables(self):
        """Insulter-specific tables (scheduled_tasks lives in the base)."""
        cursor = self.db.cursor()
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT NOT NULL
        )
        """)

    async def task_messages(self, user_id, task_name):
        result = await qa_insult()
        for chunk in split_message(f"<@{user_id}>: {result}"):
            yield {"content": chunk}

    @commands.command(name="qa_add_task")
    async def add_task_command(self, ctx, task_name: str, interval: int):
        """Add a QA task with an interval in minutes."""
        await self.schedule(ctx, task_name, interval)

    @commands.command(name="qa_remove_task")
    async def remove_task_command(self, ctx, task_id: int):
        """Remove a scheduled QA task by ID."""
        await self.remove_schedule(ctx, task_id)

    @commands.command(name="qa_list_tasks")
    async def list_tasks_command(self, ctx):
        """List your scheduled QA tasks."""
        await self.show_schedules(ctx)


async def setup(bot):
    await bot.add_cog(Insulter(bot))
    logger.info("Insulter cog loaded.")
