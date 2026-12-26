import asyncio
import inspect
import json
import logging
import time

import dice
import discord
from discord.ext import commands
from bot.utilities import get_random_image_path, split_message
from bot.constants import (
    FRIEREN_DIR,
    VOICE_RESPONSE_DEAD_QUEUE,
    VOICE_SPEECH_DEAD_QUEUE,
    WHISPER_DEAD_QUEUE,
)
from bot.redis_client import redis_client
from rapidfuzz import fuzz

logger = logging.getLogger(__name__)

HELP_PAGE_SIZE = 8


def _command_usage(cmd, prefix):
    signature = getattr(cmd, "signature", "") or ""
    if not signature:
        params = getattr(cmd, "clean_params", {}) or {}
        signature = " ".join(f"<{name}>" for name in params)
    return f"{prefix}{cmd.name}" + (f" {signature}" if signature else "")


def _command_doc(cmd):
    return inspect.cleandoc(getattr(cmd, "help", "") or "")


def _permission_hints(cmd):
    """Extract permission requirements from has_permissions-style checks."""
    hints = []
    for check in getattr(cmd, "checks", ()) or ():
        predicate = getattr(check, "predicate", None) or check
        code = getattr(predicate, "__code__", None)
        closure = getattr(predicate, "__closure__", None)
        if not code or not closure:
            continue
        for name, cell in zip(code.co_freevars, closure):
            if name != "perms":
                continue
            try:
                perms = cell.cell_contents
            except ValueError:
                continue
            if not isinstance(perms, dict) or not perms:
                continue
            needed = [perm for perm, enabled in perms.items() if enabled]
            needed += [f"not {perm}" for perm, enabled in perms.items() if not enabled]
            if needed:
                hints.append("requires " + ", ".join(needed))
    return hints


class MiscCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.bot.launch_time = discord.utils.utcnow()
        # channel_id -> last "chup" reply timestamp (per-channel rate limit)
        self._last_chup_reply = {}
        # Replace Discord's built-in help command so `help` can live here with
        # the current prefix, docstrings, categories and permissions.
        if isinstance(getattr(bot, "help_command", None), commands.DefaultHelpCommand):
            bot.help_command = None

    def _help_entries(self):
        entries = []
        seen = set()
        for cmd in getattr(self.bot, "commands", ()) or ():
            name = getattr(cmd, "name", None)
            if not name or name in seen or getattr(cmd, "hidden", False):
                continue
            seen.add(name)
            cog = getattr(cmd, "cog", None)
            category = (
                getattr(cog, "qualified_name", None)
                or getattr(cmd, "cog_name", None)
                or "General"
            )
            entries.append((category, name, cmd))
        entries.sort(key=lambda item: (str(item[0]).lower(), item[1].lower()))
        return entries

    def _format_help_entry(self, cmd, prefix):
        usage = _command_usage(cmd, prefix)
        doc = _command_doc(cmd)
        summary = doc.splitlines()[0].strip() if doc else ""
        lines = [f"**{usage}**"]
        if summary:
            lines.append(summary)
        extras = []
        aliases = [alias for alias in getattr(cmd, "aliases", ()) if alias]
        if aliases:
            extras.append("aliases: " + ", ".join(f"{prefix}{alias}" for alias in aliases))
        hints = _permission_hints(cmd)
        if hints:
            extras.append("; ".join(hints))
        if extras:
            lines.append("  " + " | ".join(extras))
        return "\n".join(lines)

    async def _send_help_page(self, ctx, page):
        prefix = getattr(ctx, "prefix", None) or "!"
        entries = self._help_entries()
        if not entries:
            await ctx.send("No commands available.")
            return
        total_pages = max(1, (len(entries) + HELP_PAGE_SIZE - 1) // HELP_PAGE_SIZE)
        if page < 1 or page > total_pages:
            await ctx.send(
                f"Page {page} does not exist. There are {total_pages} help page(s)."
            )
            return
        start = (page - 1) * HELP_PAGE_SIZE
        lines = [f"**Help - Page {page}/{total_pages}** (prefix `{prefix}`)"]
        current_category = None
        for category, _name, cmd in entries[start : start + HELP_PAGE_SIZE]:
            if category != current_category:
                lines.append(f"\n__**{category}**__")
                current_category = category
            lines.append(self._format_help_entry(cmd, prefix))
        lines.append(
            f"\nUse `{prefix}help <page>` to page through commands or "
            f"`{prefix}help <command>` for details."
        )
        for chunk in split_message("\n".join(lines)):
            await ctx.send(chunk)

    async def _send_command_detail(self, ctx, cmd):
        prefix = getattr(ctx, "prefix", None) or "!"
        lines = [f"**{_command_usage(cmd, prefix)}**"]
        doc = _command_doc(cmd)
        if doc:
            lines.append(doc)
        aliases = [alias for alias in getattr(cmd, "aliases", ()) if alias]
        if aliases:
            lines.append("Aliases: " + ", ".join(f"{prefix}{alias}" for alias in aliases))
        hints = _permission_hints(cmd)
        if hints:
            lines.append("Permissions: " + "; ".join(hints))
        for chunk in split_message("\n".join(lines)):
            await ctx.send(chunk)

    @commands.command(name="help", aliases=["list", "commands"])
    async def help(self, ctx, *, arg: str = None):
        """Show commands by category, with usage, aliases and permission hints.
        Use `help <page>` to page through commands or `help <command>` for details."""
        prefix = getattr(ctx, "prefix", None) or "!"
        if arg is None or not str(arg).strip():
            await self._send_help_page(ctx, 1)
            return
        arg = str(arg).strip()
        if arg.isdigit():
            await self._send_help_page(ctx, int(arg))
            return
        name = arg[len(prefix) :] if prefix and arg.startswith(prefix) else arg
        cmd = None
        if hasattr(self.bot, "get_command"):
            cmd = self.bot.get_command(name)
        if cmd is None:
            for candidate in getattr(self.bot, "commands", ()) or ():
                if name == getattr(candidate, "name", None) or name in getattr(
                    candidate, "aliases", ()
                ):
                    cmd = candidate
                    break
        if cmd is None:
            await ctx.send(f"No command called `{arg}`. Try `{prefix}help`.")
            return
        await self._send_command_detail(ctx, cmd)

    @commands.command(name="deadletters")
    @commands.has_permissions(manage_messages=True)
    async def deadletters(self, ctx):
        """Admin: inspect the dead-letter queues (failed STT/voice jobs).
        They used to be write-only — postmortems meant digging through Redis."""

        def _snapshot():
            out = []
            for name, queue in (
                ("whisper (STT)", WHISPER_DEAD_QUEUE),
                ("responses", VOICE_RESPONSE_DEAD_QUEUE),
                ("speech (TTS/playback)", VOICE_SPEECH_DEAD_QUEUE),
            ):
                depth = redis_client.llen(queue)
                samples = redis_client.lrange(queue, 0, 4)
                out.append((name, depth, samples))
            return out

        lines = []
        for name, depth, samples in await asyncio.to_thread(_snapshot):
            lines.append(f"**{name}**: {depth} dead job(s)")
            for raw in samples:
                try:
                    job = json.loads(raw)
                except ValueError:
                    lines.append(f"> `{str(raw)[:80]}`")
                    continue
                lines.append(
                    f"> `{str(job.get('trace_id') or job.get('unique_id') or '?')[:12]}` "
                    f"{job.get('stage', '')} "
                    f"reason={job.get('dead_reason', '?')} "
                    f"attempts={job.get('attempt', '?')}"
                )
        await ctx.send("\n".join(lines))

    @commands.command()
    async def uptime(self, ctx):
        """Displays the bot's uptime."""
        delta_uptime = discord.utils.utcnow() - self.bot.launch_time
        hours, remainder = divmod(int(delta_uptime.total_seconds()), 3600)
        minutes, seconds = divmod(remainder, 60)
        await ctx.send(f"Uptime: {hours}h {minutes}m {seconds}s")

    @commands.command()
    async def check_bots(self, ctx):
        """Check the bots voicechat connectivity"""
        if not ctx.author.voice or not ctx.author.voice.channel:
            return await ctx.send("You must be in a voice channel first.")
        bots = [m.name for m in ctx.author.voice.channel.members if m.bot]
        await ctx.send(
            f"Bots found: {', '.join(bots) if bots else 'No bots detected.'}"
        )

    @commands.command()
    async def frieren(self, ctx):
        """Sends a random image from the frieren directory."""
        image_path = get_random_image_path(FRIEREN_DIR)
        logger.info(f"Image path: {image_path}")
        if image_path:
            try:
                with open(image_path, "rb") as f:
                    picture = discord.File(f)
                    await ctx.send(file=picture)
            except FileNotFoundError:
                await ctx.send("Image file not found (even though path was generated).")
        else:
            await ctx.send(f"No images found in the '{FRIEREN_DIR}' directory.")

    @commands.Cog.listener()
    async def on_message(self, message):

        if message.author.bot:
            return  # Ignore bot messages

        content = message.content.strip()

        # "chup" retort: fuzz.partial_ratio fires on any message that merely
        # contains a near-substring, so long unrelated messages triggered it.
        # Only short messages count, and reply at most once per 30s/channel.
        if len(content) <= 25 and fuzz.partial_ratio(content.lower(), "chup") > 85:
            now = time.monotonic()
            if now - self._last_chup_reply.get(message.channel.id, 0.0) > 30:
                self._last_chup_reply[message.channel.id] = now
                if len(self._last_chup_reply) > 100:
                    self._last_chup_reply.clear()
                await message.channel.send("NO U CHUP!")
                return

    @commands.command()
    async def marne(self, ctx):
        """send the url to spackmarne.com"""
        await ctx.send("<https://spackmarne.com>")

    @commands.command(name="roll", aliases=["r"])
    async def roll_dice(self, ctx, *, dice_notation: str):
        """Rolls dice using standard dice notation (e.g., !roll d20, !r 2d8+4)."""

        clean_notation = dice_notation.strip()  # Remove leading/trailing whitespace

        if not clean_notation:
            await ctx.send("Usage: `!r <dice_notation>` (e.g., `!roll 2d6+3`)")
            return

        logger.info(f"Dice roll requested by {ctx.author}: {clean_notation}")

        try:
            # The dice library handles parsing the notation string
            result = dice.roll(clean_notation)

            result_message = ""
            if isinstance(result, (int, float)):
                result_message = f"**{result}**"
            elif isinstance(result, list) and len(result) == 1:
                result_message = f"**{result[0]}**"
            elif isinstance(result, list):
                result_message = f"{str(result)}: **{sum(result)}**"
            else:  # Fallback for any other types dice might return
                result_message = f"{str(result)}"

            # Send the result back using the command context
            await ctx.send(
                f":game_die: {ctx.author.mention} rolled `{clean_notation}`: {result_message}"
            )

        except dice.DiceBaseException as e:
            logger.warning(
                f"Invalid dice notation from {ctx.author}: '{clean_notation}'. Error: {e}"
            )
            await ctx.send(
                f"Sorry {ctx.author.mention}, I couldn't understand `{clean_notation}`. Please use standard dice notation (like `d20`, `2d6+3`). Error: {e}"
            )
        except Exception as e:
            # Catch any other unexpected errors during rolling
            logger.error(
                f"Unexpected error rolling dice '{clean_notation}' for {ctx.author}: {e}",
                exc_info=True,
            )
            await ctx.send(
                "An unexpected error occurred while trying to roll the dice."
            )


async def setup(bot):
    await bot.add_cog(MiscCog(bot))
    logger.info("MISC Cog loaded successfully.")
