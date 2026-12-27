"""User-facing commands for shared per-user preferences."""

import asyncio
import logging

from discord.ext import commands

from bot import preferences
from bot.utilities import split_message

logger = logging.getLogger(__name__)


def _prefix(ctx) -> str:
    return getattr(ctx, "prefix", None) or "!"


class PreferencesCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _read(self, ctx):
        try:
            return await asyncio.to_thread(
                preferences.get_preferences, ctx.author.id
            )
        except Exception as exc:
            logger.warning(
                "preferences.read_command_failed error=%s", type(exc).__name__
            )
            return None

    async def _write(self, ctx, **fields):
        try:
            return await asyncio.to_thread(
                preferences.set_preferences, ctx.author.id, **fields
            )
        except Exception as exc:
            logger.warning(
                "preferences.write_command_failed error=%s", type(exc).__name__
            )
            return None

    @commands.command(name="timezone")
    async def timezone_command(self, ctx, name: str = ""):
        """Show your timezone, or set it to an IANA name such as Europe/London. Use auto to clear it and use the server's local time."""
        prefix = _prefix(ctx)
        value = (name or "").strip()
        if not value or value.casefold() == "show":
            prefs = await self._read(ctx)
            if prefs is None:
                await ctx.send("Could not load your preferences right now.")
                return
            if prefs.timezone:
                await ctx.send(f"Your timezone is `{prefs.timezone}`.")
            else:
                await ctx.send(
                    "Your timezone is not set — using the server's local time. "
                    f"Set one with `{prefix}timezone <Area/City>`, or clear it "
                    f"with `{prefix}timezone auto`."
                )
            return
        if value.casefold() in {"auto", "clear", "none"}:
            if await self._write(ctx, timezone=None) is None:
                await ctx.send("Could not save your timezone right now.")
                return
            await ctx.send("Timezone cleared — using the server's local time.")
            return
        try:
            timezone_name = preferences.validate_timezone(value)
        except ValueError as exc:
            await ctx.send(str(exc))
            return
        saved = await self._write(ctx, timezone=timezone_name)
        if saved is None:
            await ctx.send("Could not save your timezone right now.")
            return
        await ctx.send(f"Timezone set to `{saved.timezone}`.")

    @commands.command(name="units")
    async def units_command(self, ctx, value: str = ""):
        """Show your preferred units, or set them to metric or imperial."""
        prefix = _prefix(ctx)
        choice = (value or "").strip()
        if not choice or choice.casefold() == "show":
            prefs = await self._read(ctx)
            if prefs is None:
                await ctx.send("Could not load your preferences right now.")
                return
            await ctx.send(
                f"Your units are `{prefs.units}`. "
                f"Set metric or imperial with `{prefix}units <metric|imperial>`."
            )
            return
        try:
            units = preferences.validate_units(choice)
        except ValueError:
            await ctx.send("Units must be `metric` or `imperial`.")
            return
        saved = await self._write(ctx, units=units)
        if saved is None:
            await ctx.send("Could not save your units right now.")
            return
        await ctx.send(f"Units set to `{saved.units}`.")

    @commands.command(name="prefs", aliases=["preferences"])
    async def prefs_command(self, ctx):
        """Show your saved timezone, units, and weather location."""
        prefix = _prefix(ctx)
        prefs = await self._read(ctx)
        if prefs is None:
            await ctx.send("Could not load your preferences right now.")
            return
        timezone_text = prefs.timezone or "not set (server local time)"
        if prefs.location and prefs.country:
            location_text = f"{prefs.location}, {prefs.country}"
        else:
            location_text = prefs.location or prefs.country or "not set"
        lines = [
            "**Your preferences**",
            f"Timezone: `{timezone_text}`",
            f"Units: `{prefs.units}`",
            f"Location: {location_text}",
            "",
            f"Change them with `{prefix}timezone <Area/City|auto>` and "
            f"`{prefix}units <metric|imperial>`.",
        ]
        for chunk in split_message("\n".join(lines)):
            await ctx.send(chunk)


async def setup(bot):
    await bot.add_cog(PreferencesCog(bot))
    logger.info("PreferencesCog loaded.")
