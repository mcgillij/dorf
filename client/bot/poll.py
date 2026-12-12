import logging
import asyncio
import discord
from discord.ext import commands

logger = logging.getLogger(__name__)

POLL_SECONDS = 300


class PollCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.active_polls = set()

    async def cog_unload(self):
        for task in self.active_polls:
            task.cancel()
        await asyncio.gather(*self.active_polls, return_exceptions=True)

    @commands.command(name="poll", aliases=["p"])
    async def poll(self, ctx, *, question: str):
        """Create a poll that automatically ends after 5 minutes. format: <question>:str"""
        embed = discord.Embed(
            title="📊 New Poll!",
            description=f"{question}\n\n*Poll ends in 5 minutes!*",
            color=discord.Color.blue(),
        )
        view = PollView()
        try:
            message = await ctx.send(embed=embed, view=view)
        except (Exception, asyncio.CancelledError):
            view.close_poll()
            raise

        def release(task):
            # A task cancelled before its first step never enters a finally block.
            view.close_poll()
            self.active_polls.discard(task)
            if not task.cancelled() and task.exception():
                logger.error("Poll close failed", exc_info=task.exception())

        task = asyncio.create_task(close_poll_after_delay(message, question, view))
        self.active_polls.add(task)
        task.add_done_callback(release)


async def close_poll_after_delay(message, question, view):
    await asyncio.sleep(POLL_SECONDS)
    view.close_poll()
    embed = discord.Embed(
        title="📋 Poll Ended!",
        description=f"**{question}**\n\n👍 Yes: {view.votes_yes}\n👎 No: {view.votes_no}",
        color=discord.Color.gold(),
    )
    try:
        await message.edit(embed=embed, view=view)
    except discord.NotFound:
        pass  # Message or channel was removed while the poll was open.


async def setup(bot):
    await bot.add_cog(PollCog(bot))
    logger.info("POLL Cog loaded successfully.")


class PollView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.is_closed = False
        self.votes_yes = 0
        self.votes_no = 0
        self.voters = set()  # Set of user IDs who already voted

    @discord.ui.button(
        label="👍 Yes", style=discord.ButtonStyle.success, custom_id="poll_yes"
    )
    async def yes_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        if self.is_closed:
            await interaction.response.send_message(
                "⏳ This poll has ended. You can't vote anymore!", ephemeral=True
            )
            return
        if interaction.user.id in self.voters:
            await interaction.response.send_message(
                "❌ You already voted!", ephemeral=True
            )
            return

        self.voters.add(interaction.user.id)
        self.votes_yes += 1
        await interaction.response.send_message("✅ You voted YES!", ephemeral=True)

    @discord.ui.button(
        label="👎 No", style=discord.ButtonStyle.danger, custom_id="poll_no"
    )
    async def no_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        if self.is_closed:
            await interaction.response.send_message(
                "⏳ This poll has ended. You can't vote anymore!", ephemeral=True
            )
            return
        if interaction.user.id in self.voters:
            await interaction.response.send_message(
                "❌ You already voted!", ephemeral=True
            )
            return

        self.voters.add(interaction.user.id)
        self.votes_no += 1
        await interaction.response.send_message("✅ You voted NO!", ephemeral=True)

    def close_poll(self):
        self.is_closed = True
        self.stop()
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True  # Disable all buttons
