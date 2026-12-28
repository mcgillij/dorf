"""Discord commands for opt-in conversation memory settings and resets."""

import asyncio
import logging

from discord import app_commands
from discord.ext import commands

from bot import config, history, memory, server_config
from bot.slash import filter_choices, respond_autocomplete

logger = logging.getLogger(__name__)

PERMISSION_MESSAGE = (
    "You need the Manage Messages permission to change memory settings."
)
ROOM_NOT_CONFIGURED = (
    "Voice room is not configured; set VOICE_CHANNEL_ID and GUILD_ID."
)


def _int_id(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


class MemoryCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    def _persona(self) -> str:
        persona = getattr(self.bot, "persona", None) or "derf"
        return str(persona).strip().lower() or "derf"

    @staticmethod
    def _prefix(ctx) -> str:
        prefix = getattr(ctx, "prefix", None) or "!"
        return str(prefix)

    @staticmethod
    def _context_ids(ctx):
        guild = getattr(ctx, "guild", None)
        guild_id = _int_id(getattr(guild, "id", 0)) if guild is not None else 0
        channel = getattr(ctx, "channel", None)
        raw_channel_id = getattr(channel, "id", None)
        channel_id = _int_id(raw_channel_id) if raw_channel_id is not None else 0
        author = getattr(ctx, "author", None)
        raw_user_id = getattr(author, "id", None)
        user_id = _int_id(raw_user_id) if raw_user_id is not None else None
        return guild_id, channel_id, user_id

    def _voice_room_ids(self):
        room = getattr(getattr(self.bot, "voice_session", None), "room", None)
        if room is not None:
            guild_id = _int_id(getattr(room, "guild_id", None))
            channel_id = _int_id(getattr(room, "channel_id", None))
        else:
            guild_id = _int_id(config.GUILD_ID)
            channel_id = _int_id(
                server_config.get_voice_channel_id(guild_id)
                or config.VOICE_CHANNEL_ID
            )
        return guild_id, channel_id

    def _configured_guild_id(self) -> int:
        room_guild, _room_channel = self._voice_room_ids()
        if room_guild > 0:
            return room_guild
        return _int_id(config.GUILD_ID)

    @staticmethod
    def _has_manage(channel, author) -> bool:
        permissions_for = getattr(channel, "permissions_for", None)
        if callable(permissions_for):
            try:
                perms = permissions_for(author)
                return bool(getattr(perms, "manage_messages", False))
            except Exception:
                pass
        try:
            perms = getattr(author, "guild_permissions", None)
            return bool(getattr(perms, "manage_messages", False))
        except Exception:
            return False

    def _can_manage(self, ctx, *, allow_dm: bool = False) -> bool:
        if getattr(ctx, "guild", None) is None:
            return allow_dm
        return self._has_manage(
            getattr(ctx, "channel", None), getattr(ctx, "author", None)
        )

    def _in_target_guild(self, ctx) -> bool:
        guild = getattr(ctx, "guild", None)
        if guild is None:
            return False
        target_guild = self._configured_guild_id()
        return target_guild > 0 and _int_id(getattr(guild, "id", None)) == target_guild

    def _can_manage_target_guild(self, ctx) -> bool:
        if not self._in_target_guild(ctx):
            return False
        return self._can_manage(ctx)

    async def _deny_permission(self, ctx):
        await ctx.send(PERMISSION_MESSAGE)

    @staticmethod
    async def _usage(ctx):
        prefix = MemoryCog._prefix(ctx)
        await ctx.send(
            f"Usage: `{prefix}memory` or `{prefix}memory status`, "
            f"`{prefix}memory on`, `{prefix}memory on channel`, "
            f"`{prefix}memory off`, `{prefix}memory mode <none|user|channel>`, "
            f"`{prefix}memory clear`, `{prefix}memory room ...`, "
            f"`{prefix}memory pet ...`, `{prefix}reset`, `{prefix}newchat`."
        )

    async def _show_status(self, ctx):
        persona = self._persona()
        guild_id, channel_id, _user_id = self._context_ids(ctx)
        voice_guild, voice_channel = self._voice_room_ids()
        voice_configured = voice_guild > 0 and voice_channel > 0

        def read_modes():
            text_mode = memory.get_text_mode(persona, guild_id, channel_id)
            if voice_configured:
                voice_mode = memory.get_voice_mode(
                    persona, voice_guild, voice_channel
                )
            else:
                voice_mode = "none"
            return text_mode, voice_mode, memory.get_pet_mode(persona)

        text_mode, voice_mode, pet_mode = await asyncio.to_thread(read_modes)
        prefix = self._prefix(ctx)
        voice_line = f"Voice mode: {voice_mode}"
        if not voice_configured:
            voice_line += " (voice room not configured)"
        lines = [
            f"Memory status for {persona} (prefix `{prefix}`)",
            f"Text mode: {text_mode}",
            voice_line,
            f"Pet mode: {pet_mode}",
            (
                "Limits: "
                f"{config.CHAT_HISTORY_MAX_MESSAGES} messages, "
                f"{config.CHAT_HISTORY_MAX_AGE_DAYS}d max age, "
                f"{config.CHAT_HISTORY_SESSION_TTL_HOURS}h idle session TTL, "
                f"{config.CHAT_HISTORY_MAX_CHARS} chars"
            ),
            (
                f"Text: `{prefix}memory on`, `{prefix}memory on channel`, "
                f"`{prefix}memory off`, "
                f"`{prefix}memory mode <none|user|channel>`, "
                f"`{prefix}memory clear`"
            ),
            f"Voice: `{prefix}memory room status|on|user|off|clear`",
            f"Pet: `{prefix}memory pet status|on|off|clear`",
            f"Reset: `{prefix}reset` or `{prefix}newchat`",
        ]
        await ctx.send("\n".join(lines))

    async def _set_text_mode(self, ctx, mode):
        guild_id, channel_id, _user_id = self._context_ids(ctx)
        if channel_id <= 0:
            await ctx.send("This channel cannot store conversation memory.")
            return
        if mode == "channel" and getattr(ctx, "guild", None) is None:
            await ctx.send("Channel memory requires a server channel.")
            return
        if not self._can_manage(ctx, allow_dm=True):
            await self._deny_permission(ctx)
            return
        persona = self._persona()
        saved = await asyncio.to_thread(
            memory.set_text_mode,
            persona,
            guild_id,
            channel_id,
            mode,
            updated_by=_user_id,
        )
        logger.info("memory.text_mode persona=%s mode=%s", persona, saved)
        await ctx.send(f"Text memory mode set to {saved}.")

    async def _clear_text(self, ctx):
        persona = self._persona()
        guild_id, channel_id, user_id = self._context_ids(ctx)
        if channel_id <= 0:
            await ctx.send("This channel cannot store conversation memory.")
            return
        mode = await asyncio.to_thread(
            memory.get_text_mode, persona, guild_id, channel_id
        )
        if mode == "channel" and not self._can_manage(ctx, allow_dm=True):
            await self._deny_permission(ctx)
            return
        can_manage = self._can_manage(ctx, allow_dm=True)
        targets: list[str] = []
        if mode == "channel":
            cid = memory.text_conversation_id(
                persona, "channel", guild_id, channel_id, user_id
            )
            if cid:
                targets.append(cid)
        elif mode == "user":
            cid = memory.text_conversation_id(
                persona, "user", guild_id, channel_id, user_id
            )
            if cid:
                targets.append(cid)
        else:
            user_cid = memory.text_conversation_id(
                persona, "user", guild_id, channel_id, user_id
            )
            if user_cid:
                targets.append(user_cid)
            if can_manage:
                channel_cid = memory.text_conversation_id(
                    persona, "channel", guild_id, channel_id, user_id
                )
                if channel_cid and channel_cid not in targets:
                    targets.append(channel_cid)
        deleted = 0
        for conversation_id in targets:
            deleted += await asyncio.to_thread(
                history.clear_conversation, conversation_id
            )
        if deleted:
            await ctx.send(
                f"Cleared {deleted} stored messages for this conversation."
            )
        elif mode == "none":
            await ctx.send("Memory is off for this channel; nothing to clear.")
        else:
            await ctx.send("No stored memory for this conversation.")

    async def _show_room_status(self, ctx):
        persona = self._persona()
        guild_id, channel_id = self._voice_room_ids()
        prefix = self._prefix(ctx)
        if guild_id <= 0 or channel_id <= 0:
            await ctx.send(
                f"{ROOM_NOT_CONFIGURED} Voice mode: none.\n"
                f"Usage: `{prefix}memory room status|on|user|off|clear`"
            )
            return
        mode = await asyncio.to_thread(
            memory.get_voice_mode, persona, guild_id, channel_id
        )
        await ctx.send(
            f"Voice room memory mode: {mode}\n"
            f"Usage: `{prefix}memory room status|on|user|off|clear`"
        )

    async def _handle_room(self, ctx, args):
        prefix = self._prefix(ctx)
        if len(args) > 1:
            await self._usage(ctx)
            return
        sub = args[0] if args else "status"
        if sub == "status":
            await self._show_room_status(ctx)
            return
        if sub in ("on", "room", "user", "off", "none"):
            if not self._can_manage_target_guild(ctx):
                await self._deny_permission(ctx)
                return
            guild_id, channel_id = self._voice_room_ids()
            if guild_id <= 0 or channel_id <= 0:
                await ctx.send(ROOM_NOT_CONFIGURED)
                return
            if sub in ("on", "room"):
                mode = "room"
            elif sub == "user":
                mode = "user"
            else:
                mode = "none"
            persona = self._persona()
            _guild, _channel, user_id = self._context_ids(ctx)
            saved = await asyncio.to_thread(
                memory.set_voice_mode,
                persona,
                guild_id,
                channel_id,
                mode,
                updated_by=user_id,
            )
            logger.info("memory.voice_mode persona=%s mode=%s", persona, saved)
            await ctx.send(f"Voice memory mode set to {saved}.")
            return
        if sub == "clear":
            guild_id, channel_id = self._voice_room_ids()
            if guild_id <= 0 or channel_id <= 0:
                await ctx.send(ROOM_NOT_CONFIGURED)
                return
            if not self._in_target_guild(ctx):
                await self._deny_permission(ctx)
                return
            persona = self._persona()
            mode = await asyncio.to_thread(
                memory.get_voice_mode, persona, guild_id, channel_id
            )
            can_manage = self._can_manage_target_guild(ctx)
            if mode == "room" and not can_manage:
                await self._deny_permission(ctx)
                return
            _guild, _channel, user_id = self._context_ids(ctx)
            targets: list[str] = []
            if mode == "room":
                cid = memory.voice_conversation_id(
                    persona, "room", guild_id, channel_id, user_id
                )
                if cid:
                    targets.append(cid)
            elif mode == "user":
                cid = memory.voice_conversation_id(
                    persona, "user", guild_id, channel_id, user_id
                )
                if cid:
                    targets.append(cid)
            else:
                user_cid = memory.voice_conversation_id(
                    persona, "user", guild_id, channel_id, user_id
                )
                if user_cid:
                    targets.append(user_cid)
                if can_manage:
                    room_cid = memory.voice_conversation_id(
                        persona, "room", guild_id, channel_id, user_id
                    )
                    if room_cid and room_cid not in targets:
                        targets.append(room_cid)
            deleted = 0
            for conversation_id in targets:
                deleted += await asyncio.to_thread(
                    history.clear_conversation, conversation_id
                )
            if deleted:
                await ctx.send(
                    f"Cleared {deleted} stored voice messages for this conversation."
                )
            elif mode == "none":
                await ctx.send("Voice memory is off for this room; nothing to clear.")
            else:
                await ctx.send("No stored voice memory for this conversation.")
            return
        await ctx.send(
            f"Unknown room option. Usage: "
            f"`{prefix}memory room status|on|user|off|clear`."
        )

    async def _show_pet_status(self, ctx):
        persona = self._persona()
        prefix = self._prefix(ctx)
        mode = await asyncio.to_thread(memory.get_pet_mode, persona)
        await ctx.send(
            f"Pet memory mode: {mode}\n"
            f"Usage: `{prefix}memory pet status|on|off|clear`"
        )

    async def _handle_pet(self, ctx, args):
        prefix = self._prefix(ctx)
        if len(args) > 1:
            await self._usage(ctx)
            return
        sub = args[0] if args else "status"
        if sub == "status":
            await self._show_pet_status(ctx)
            return
        if sub in ("on", "off", "none", "clear"):
            if not self._can_manage_target_guild(ctx):
                await self._deny_permission(ctx)
                return
            persona = self._persona()
            if sub == "clear":
                deleted = await asyncio.to_thread(memory.clear_pet_scope)
                if deleted:
                    await ctx.send(f"Cleared {deleted} stored pet messages.")
                else:
                    await ctx.send("No stored pet memory.")
                return
            mode = "pet" if sub == "on" else "none"
            _guild, _channel, user_id = self._context_ids(ctx)
            saved = await asyncio.to_thread(
                memory.set_pet_mode,
                persona,
                mode,
                updated_by=user_id,
            )
            logger.info("memory.pet_mode persona=%s mode=%s", persona, saved)
            await ctx.send(f"Pet memory mode set to {saved}.")
            return
        await ctx.send(
            f"Unknown pet option. Usage: "
            f"`{prefix}memory pet status|on|off|clear`."
        )

    @commands.hybrid_command(
        name="memory",
        description="Show or change opt-in conversation memory settings.",
    )
    @app_commands.describe(arg="status, on, off, mode, clear, room, or pet")
    async def memory(self, ctx, *, arg: str = ""):
        """Show or change opt-in conversation memory settings.
        Examples: `!memory status`, `!memory on`, `!memory on channel`,
        `!memory off`, `!memory mode user`, `!memory clear`,
        `!memory room on`, `!memory room user`, `!memory room clear`,
        `!memory pet on`, `!memory pet clear`."""
        words = " ".join((arg or "").strip().lower().split())
        parts = words.split() if words else []
        if not parts or parts[0] == "status":
            if len(parts) > 1:
                await self._usage(ctx)
                return
            await self._show_status(ctx)
            return
        command = parts[0]
        rest = parts[1:]
        if command == "on":
            if not rest:
                await self._set_text_mode(ctx, "user")
            elif rest == ["channel"]:
                await self._set_text_mode(ctx, "channel")
            else:
                await self._usage(ctx)
            return
        if command == "channel":
            if rest == ["on"]:
                await self._set_text_mode(ctx, "channel")
            elif rest == ["off"]:
                await self._set_text_mode(ctx, "none")
            else:
                await self._usage(ctx)
            return
        if command == "off":
            if rest:
                await self._usage(ctx)
                return
            await self._set_text_mode(ctx, "none")
            return
        if command == "mode":
            if len(rest) != 1:
                await self._usage(ctx)
                return
            requested = rest[0]
            if requested == "off":
                requested = "none"
            if requested not in memory.TEXT_MODES:
                await ctx.send(
                    "Unknown text mode. Use `none`, `off`, `user`, or `channel`."
                )
                return
            await self._set_text_mode(ctx, requested)
            return
        if command == "clear":
            if rest:
                await self._usage(ctx)
                return
            await self._clear_text(ctx)
            return
        if command == "room":
            await self._handle_room(ctx, rest)
            return
        if command == "pet":
            await self._handle_pet(ctx, rest)
            return
        await ctx.send(
            f"Unknown memory option `{command}`. Try `{self._prefix(ctx)}memory` "
            "to see status and usage."
        )

    @memory.autocomplete("arg")
    async def memory_autocomplete(self, interaction, current):
        options = (
            "status",
            "on",
            "off",
            "on channel",
            "clear",
            "mode none",
            "mode user",
            "mode channel",
            "room status",
            "room on",
            "room user",
            "room off",
            "room clear",
            "pet status",
            "pet on",
            "pet off",
            "pet clear",
        )
        await respond_autocomplete(
            interaction, filter_choices([(item, item) for item in options], current)
        )

    @commands.hybrid_command(
        name="reset",
        aliases=["newchat"],
        description="Clear stored text memory for this conversation.",
    )
    async def reset(self, ctx):
        """Clear stored text memory for this conversation. Alias: `newchat`."""
        await self._clear_text(ctx)


async def setup(bot):
    await bot.add_cog(MemoryCog(bot))
