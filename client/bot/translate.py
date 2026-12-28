import logging

from discord.ext import commands
from bot.lms import translate_to_indian, translate_to_english
from bot.slash import maybe_defer

logger = logging.getLogger(__name__)


class Translate(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.command(
        name="to_english",
        aliases=[
            "translate_to_english",
            "translate_indian",
            "tr",
            "archa",
            "marathi_to_english",
            "from_marathi",
        ],
    )
    async def translate_to_english(self, ctx, *, text: str):
        """Translate Marathi text to English (alias: translate_indian, tr)."""
        await maybe_defer(ctx)
        try:
            translated_text = await translate_to_english(text)
        except Exception as e:
            logger.error("translation.failed error=%s", type(e).__name__)
            await ctx.send(
                "Translation failed — LM Studio may be down or misconfigured."
            )
            return
        # send the message back to the channel
        await ctx.send(f"{translated_text}")

    @commands.command(
        name="to_marathi",
        aliases=[
            "translate_to_marathi",
            "translate_english",
            "tra",
            "rarcha",
            "english_to_marathi",
            "to_indian",
        ],
    )
    async def translate_to_indian(self, ctx, *, text: str):
        """Translate English text to Marathi (alias: translate_english, tra)."""
        await maybe_defer(ctx)
        try:
            translated_text = await translate_to_indian(text)
        except Exception as e:
            logger.error("translation.failed error=%s", type(e).__name__)
            await ctx.send(
                "Translation failed — LM Studio may be down or misconfigured."
            )
            return
        # send the message back to the channel
        await ctx.send(f"{translated_text}")


async def setup(bot):
    await bot.add_cog(Translate(bot))
    logger.info("Translate cog loaded.")
