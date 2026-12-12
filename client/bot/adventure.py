import random
import asyncio
import lmstudio as lms
from lmstudio import Chat
from discord.ext import commands
import logging

from bot.guild_scope import in_configured_guild

logger = logging.getLogger(__name__)

DISCORD_MSG_LIMIT = 2000


def chunk_discord_content(content: str, limit: int = 1900) -> list[str]:
    """Split text into Discord-safe chunks (hard 2000-char API limit,
    error 50035). Prefer paragraph breaks so the story stays readable; a
    paragraph-less wall of text gets hard-split instead of dropped."""
    content = content.strip()
    if len(content) <= limit:
        return [content] if content else []
    chunks = []
    while len(content) > limit:
        split_at = content.rfind("\n\n", 0, limit)
        if split_at < limit // 2:  # no sensible paragraph break up front
            split_at = content.rfind("\n", 0, limit)
        if split_at < limit // 2:
            split_at = limit
        chunks.append(content[:split_at].strip())
        content = content[split_at:].strip()
    if content:
        chunks.append(content)
    return chunks


class Adventure(commands.Cog):
    def __init__(self, bot):
        logger.info("ADVENTURE TIME!")
        self.bot = bot
        # Lazy-loaded: lms.llm() connects to LM Studio and blocks; doing it at
        # cog-load time used to abort on_ready (and the whole voice pipeline)
        # whenever LM Studio was down.
        self._model = None
        self.active_quests = {}

    @property
    def model(self):
        if self._model is None:
            self._model = lms.llm()
        return self._model

    async def _respond(self, chat) -> str:
        # lmstudio calls are blocking; run them off the shared event loop.
        # self.model is resolved inside the thread as well — its first access
        # runs lms.llm(), which connects to LM Studio and blocks.
        def _run():
            return self.model.respond(chat)

        prediction = await asyncio.to_thread(_run)
        content = prediction.content.strip()
        if not content:
            raise RuntimeError("Adventure received an empty model response")
        return content

    async def send_adventure_message(self, ctx, content, add_reactions=True):
        """Helper to send a message and optionally add reaction options.

        The bard's narrative regularly exceeds Discord's 2000-char limit;
        send it in chunks and react only to the last one."""
        message = None
        for part in chunk_discord_content(content):
            message = await ctx.send(part)
        if add_reactions and message is not None:
            for emoji in ["🏃‍♂️", "🥷", "⚔️"]:
                await message.add_reaction(emoji)
        return message

    @commands.command()
    async def adventure(self, ctx):
        """Start an Emoji adventure"""
        leveling_cog = self.bot.get_cog("Leveling") if in_configured_guild(ctx.guild) else None
        if leveling_cog:
            user_stats = await leveling_cog.get_user_stats(ctx)
        else:
            user_stats = f"{ctx.author} the Adventurer"

        if ctx.author.id in self.active_quests:
            await ctx.send("You're already on an adventure!")
            return

        self.active_quests[ctx.author.id] = {"wins": 0, "losses": 0}
        try:
            await self._run_adventure(ctx, leveling_cog, user_stats)
        finally:
            # Always release the per-user lock — an LLM failure/timeout must
            # not leave the user stuck ("already on an adventure") until
            # restart.
            self.active_quests.pop(ctx.author.id, None)

    async def _run_adventure(self, ctx, leveling_cog, user_stats):
        chat = Chat(
            f"You are a retired adventuring bard guiding the user:'{user_stats}' on a heroic quest. "
            "The user will always respond with: Run away, Stealth, or Fight. "
            "Present challenges that fit these choices."
            "Do not list choices, just describe the scene/situation"
        )
        chat.add_user_message("I want to go on an adventure!")

        # First prompt
        prediction = await self._respond(chat)
        message = await self.send_adventure_message(
            ctx, f"**Your quest begins!**\n\n{prediction}"
        )

        while True:
            # Wait for player reaction
            def check(reaction, user):
                return (
                    user == ctx.author
                    and str(reaction.emoji) in ["🏃‍♂️", "🥷", "⚔️"]
                    and reaction.message.id == message.id
                )

            try:
                reaction, user = await self.bot.wait_for(
                    "reaction_add", timeout=120.0, check=check
                )
            except asyncio.TimeoutError:
                await ctx.send("You hesitated too long... the opportunity vanished.")
                return

            # Map emoji to action
            choice_map = {"🏃‍♂️": "Run away", "🥷": "Stealth", "⚔️": "Fight"}
            choice = choice_map[str(reaction.emoji)]

            await ctx.send(f"You chose to **{choice}**! Rolling the dice... 🎲🎲")

            # Determine success/failure chances
            success_chance = {
                "Run away": 0.8,  # 80%
                "Stealth": 0.65,  # 65%
                "Fight": 0.5,  # 50%
            }

            # Roll
            roll = random.random()
            passed = roll < success_chance[choice]

            # Update history
            if passed:
                chat.add_user_message(f"I choose to {choice} and I succeed!")
                outcome_text = "**Success!** 🎉 overcame the challenge!"
                self.active_quests[ctx.author.id]["wins"] += 1
            else:
                chat.add_user_message(f"I choose to {choice} but I fail...")
                outcome_text = "**Failure!** 😢 You were bested by the challenge."
                self.active_quests[ctx.author.id]["losses"] += 1

            # Show updated win/loss
            wins = self.active_quests[ctx.author.id]["wins"]
            losses = self.active_quests[ctx.author.id]["losses"]

            # Check end conditions FIRST
            if wins >= 3 or losses >= 3:
                # 🌟 Adventure is ending! No more reactions, no more choices.

                # Create a fresh summarizing chat
                summary_chat = Chat(
                    "You are a bard who summarizes completed adventures. "
                    f"Create a short, satisfying ending for the {user_stats} quest without offering any new choices."
                )

                if wins >= 3:
                    summary_chat.add_user_message(
                        f"The {user_stats} completed their adventure with 3 victories."
                    )
                    xp_earned = random.randint(100, 150)
                    end_text = f"🏆 **Victory!** {user_stats} conquered your adventure with {wins} successes!"
                else:
                    summary_chat.add_user_message(
                        f"The {user_stats} failed their adventure after 3 defeats."
                    )
                    xp_earned = random.randint(30, 50)
                    end_text = (
                        f"💀 **Defeat!** {user_stats} fell after {losses} failures."
                    )

                # Get final story
                final_story = await self._respond(summary_chat)

                await ctx.send(end_text)
                for part in chunk_discord_content(final_story):
                    await ctx.send(part)

                # Award XP (add_xp returns the amount actually granted —
                # the chat cooldown can silently swallow the reward)
                granted = 0
                if leveling_cog:
                    granted = (
                        await leveling_cog.add_xp(
                            ctx.author.id, xp_earned, guild=ctx.guild
                        )
                        or 0
                    )

                if granted > 0:
                    await ctx.send(f"You gained **{granted} XP** from your journey!")
                elif leveling_cog:
                    await ctx.send(
                        "Your recent chatter dulled the reward — no XP this time!"
                    )

                return  # End command here!

            # 🚀 Adventure still ongoing, continue
            continuation = await self._respond(chat)

            # Send next adventure message (with reactions)
            message = await self.send_adventure_message(
                ctx,
                f"{outcome_text}\n\nWins: **{wins}**, Losses: **{losses}**\n\n{continuation}",
                add_reactions=True,
            )


async def setup(bot):
    await bot.add_cog(Adventure(bot))
