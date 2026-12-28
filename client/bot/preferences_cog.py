"""User-facing commands for shared per-user preferences."""

import asyncio
import logging

from discord import app_commands
from discord.ext import commands

from bot import language, preferences, server_config
from bot.guild_scope import configured_guild_id
from bot.slash import (
    filter_choices,
    language_entries,
    maybe_defer,
    prefix_tokens,
    respond_autocomplete,
    timezone_entries,
)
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

    @commands.hybrid_command(
        name="timezone",
        description="Show or set your timezone (IANA name, or auto to clear).",
    )
    @app_commands.describe(name="IANA timezone like Europe/London, or auto")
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

    @commands.hybrid_command(
        name="units",
        description="Show or set your preferred units (metric or imperial).",
    )
    @app_commands.describe(value="metric, imperial, or show")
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

    @commands.hybrid_command(
        name="language",
        aliases=["lang"],
        description="Show or set your language, or the server default (Manage Server).",
    )
    @app_commands.describe(
        action="show, set, guild, list, auto, or help",
        value="language code (e.g. en, mr, auto) or guild sub-action",
    )
    async def language_command(self, ctx, action: str = None, value: str = None):
        """Show or set your language, or (Manage Server) this server's default.

        Usage: `language`, `language show`, `language set <code>`,
        `language guild [show]`, `language guild <code>`, `language list`.
        Use `auto` to detect the input language. Existing translation commands
        keep working under their previous names and aliases.
        """
        await maybe_defer(ctx)
        prefix = _prefix(ctx)
        tokens = [
            str(token).strip()
            for token in prefix_tokens(ctx, [action, value])
            if token is not None and str(token).strip()
        ]
        action = tokens[0].casefold() if tokens else "show"

        if action in ("help", "usage"):
            await ctx.send(
                f"Use `{prefix}language` to see your language and the server "
                f"default, `{prefix}language set <code>` to set yours, "
                f"`{prefix}language guild <code>` (Manage Server) to set the "
                f"server default, `{prefix}language list` for codes, or "
                f"`{prefix}language set auto` to detect input language."
            )
            return
        if action in ("list", "catalog", "codes"):
            codes = ", ".join(
                f"`{entry['code']}`" for entry in language.LANGUAGE_CATALOG
            )
            await ctx.send(f"Supported languages: {codes}.")
            return

        guild_id = None
        guild = getattr(ctx, "guild", None)
        if guild is not None:
            try:
                guild_id = int(getattr(guild, "id", 0) or 0)
            except (TypeError, ValueError):
                guild_id = None
            if guild_id is not None and guild_id <= 0:
                guild_id = None

        if action in ("guild", "server"):
            rest = tokens[1:]
            if rest and rest[0].casefold() in ("set", "default"):
                rest = rest[1:]
            if not rest or rest[0].casefold() in ("show", "status"):
                if guild_id is None:
                    await ctx.send("Use this in a server to view its language.")
                    return
                prefs = await self._read(ctx)
                try:
                    guild_language = await asyncio.to_thread(
                        server_config.get_guild_language, guild_id
                    )
                except Exception as exc:
                    logger.warning(
                        "language.guild_read_failed error=%s", type(exc).__name__
                    )
                    guild_language = language.AUTO_LANGUAGE
                lines = [
                    "**Language settings**",
                    f"Server default: `{guild_language}`",
                ]
                if prefs is not None:
                    lines.append(f"Your language: `{prefs.language}`")
                lines.append(
                    f"Set the server default with "
                    f"`{prefix}language guild <code>`."
                )
                await ctx.send("\n".join(lines))
                return
            if guild_id is None:
                await ctx.send(
                    "Run this command in a server to set its default language."
                )
                return
            author = getattr(ctx, "author", None)
            permissions = getattr(author, "guild_permissions", None)
            if not getattr(permissions, "manage_guild", False):
                configured = configured_guild_id()
                if configured is not None and guild_id != configured:
                    await ctx.send(
                        "This command is only available in the configured server."
                    )
                    return
                await ctx.send(
                    "You need the Manage Server permission to set the server language."
                )
                return
            configured = configured_guild_id()
            if configured is not None and guild_id != configured:
                await ctx.send(
                    "This command is only available in the configured server."
                )
                return
            value = " ".join(rest)
            try:
                canonical = language.validate_language_preference(value)
            except ValueError as exc:
                await ctx.send(str(exc))
                return
            try:
                saved = await asyncio.to_thread(
                    server_config.set_guild_language,
                    guild_id,
                    canonical,
                    updated_by=getattr(author, "id", None),
                )
            except Exception as exc:
                logger.warning(
                    "language.guild_write_failed error=%s", type(exc).__name__
                )
                await ctx.send("Could not save the server language right now.")
                return
            if saved == language.AUTO_LANGUAGE:
                await ctx.send(
                    "Server language cleared — using auto-detection by default."
                )
            else:
                await ctx.send(
                    f"Server default language set to `{saved}` "
                    f"({language.language_label(saved)})."
                )
            return

        if action in ("set", "use"):
            value = " ".join(tokens[1:])
            if not value:
                await ctx.send(f"Usage: `{prefix}language set <code|auto>`")
                return
        elif action in ("show", "status"):
            value = None
        elif action in ("auto", "clear", "reset", "none"):
            value = "auto"
        else:
            value = " ".join(tokens)

        if value is not None:
            try:
                canonical = language.validate_language_preference(value)
            except ValueError as exc:
                await ctx.send(str(exc))
                return
            saved = await self._write(ctx, language=canonical)
            if saved is None:
                await ctx.send("Could not save your language right now.")
                return
            if saved.language == language.AUTO_LANGUAGE:
                await ctx.send(
                    "Your language is set to `auto` — replies follow the "
                    "detected input language."
                )
            else:
                await ctx.send(
                    f"Your language is set to `{saved.language}` "
                    f"({language.language_label(saved.language)})."
                )
            return

        prefs = await self._read(ctx)
        if prefs is None:
            await ctx.send("Could not load your preferences right now.")
            return
        guild_language = language.AUTO_LANGUAGE
        if guild_id is not None:
            try:
                guild_language = await asyncio.to_thread(
                    server_config.get_guild_language, guild_id
                )
            except Exception:
                guild_language = language.AUTO_LANGUAGE
        lines = [
            "**Language settings**",
            f"Your language: `{prefs.language}` "
            f"({language.language_label(prefs.language)})",
        ]
        if guild_id is not None:
            lines.append(f"Server default: `{guild_language}`")
        lines.extend([
            "",
            f"Set yours with `{prefix}language set <code>`; "
            f"`auto` detects the input language.",
            f"Server admins can set a default with "
            f"`{prefix}language guild <code>`.",
        ])
        for chunk in split_message("\n".join(lines)):
            await ctx.send(chunk)

    @commands.hybrid_command(
        name="prefs",
        aliases=["preferences"],
        description="Show your saved timezone, units, weather location, and language.",
    )
    async def prefs_command(self, ctx):
        """Show your saved timezone, units, weather location, and language."""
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
            f"Language: `{prefs.language}`",
            "",
            f"Change them with `{prefix}timezone <Area/City|auto>`, "
            f"`{prefix}units <metric|imperial>`, and "
            f"`{prefix}language set <code>`.",
        ]
        for chunk in split_message("\n".join(lines)):
            await ctx.send(chunk)

    @timezone_command.autocomplete("name")
    async def timezone_autocomplete(self, interaction, current):
        await respond_autocomplete(
            interaction, filter_choices(timezone_entries(), current)
        )

    @units_command.autocomplete("value")
    async def units_autocomplete(self, interaction, current):
        values = ("metric", "imperial", "show")
        await respond_autocomplete(
            interaction, filter_choices([(v, v) for v in values], current)
        )

    @language_command.autocomplete("action")
    async def language_action_autocomplete(self, interaction, current):
        values = ("show", "set", "guild", "list", "auto", "help")
        await respond_autocomplete(
            interaction, filter_choices([(v, v) for v in values], current)
        )

    @language_command.autocomplete("value")
    async def language_value_autocomplete(self, interaction, current):
        await respond_autocomplete(
            interaction, filter_choices(language_entries(), current)
        )


async def setup(bot):
    await bot.add_cog(PreferencesCog(bot))
    logger.info("PreferencesCog loaded.")
