import asyncio
import inspect
import logging
import os
import platform
import time
from urllib.parse import urlparse

import dice
import discord
import trafilatura
from discord.ext import commands
from bot import config, lms, personas, prompts, server_config
from bot import tts as tts_pkg
from bot.log_digest import recent_error_digest
from bot.slash import (
    DICE_NOTATIONS,
    filter_choices,
    maybe_defer,
    prefix_tokens,
    respond_autocomplete,
)
from bot.admin_commands import (
    DEADLETTER_MAX_ACTION_ITEMS,
    DeadLetterConfirmView,
    DeadLetterError,
    bot_persona,
    build_deadletter_plan,
    build_health_embed,
    clip_text,
    collect_infra_health,
    dead_queue_label,
    execute_deadletter_plan,
    fetch_deadletter_page,
    format_deadletter_page,
    format_uptime,
    parse_deadletter_args,
)
from bot.utilities import get_random_image_path, split_message
from bot.constants import (
    FRIEREN_DIR,
    TTS_PROVIDER,
)
from bot.redis_client import redis_client
from rapidfuzz import fuzz

logger = logging.getLogger(__name__)

HELP_PAGE_SIZE = 8
SUMMARIZE_MAX_CHARS = 20000
SUMMARIZE_FETCH_TIMEOUT_S = 15.0


def _looks_like_url(text):
    candidate = text.strip()
    if candidate.startswith("<") and candidate.endswith(">"):
        candidate = candidate[1:-1].strip()
    if not candidate or any(ch.isspace() for ch in candidate):
        return False
    parsed = urlparse(candidate)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _fetch_readable_url(url):
    downloaded = trafilatura.fetch_url(url)
    if not downloaded:
        return ""
    return trafilatura.extract(downloaded) or ""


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


def _admin_or_owner_check():
    """Require Manage Messages, or the configured owner Discord user."""
    perms = {"manage_messages": True}

    async def predicate(ctx):
        author = getattr(ctx, "author", None)
        author_id = getattr(author, "id", None)
        if config.discord_diagnostics_allowed(author_id):
            return True
        if perms.get("manage_messages"):
            guild_permissions = getattr(author, "guild_permissions", None)
            if getattr(guild_permissions, "manage_messages", False):
                return True
        raise commands.MissingPermissions(["manage_messages"])

    return commands.check(predicate)


class MiscCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.bot.launch_time = discord.utils.utcnow()
        # Monotonic process/cog start keeps uptime stable across wall-clock
        # changes. Existing launch_time stays as a fallback.
        self._started_monotonic = time.monotonic()
        # channel_id -> last "chup" reply timestamp (per-channel rate limit)
        self._last_chup_reply = {}
        # Replace Discord's built-in help command so `help` can live here with
        # the current prefix, docstrings, categories and permissions.
        if isinstance(getattr(bot, "help_command", None), commands.DefaultHelpCommand):
            bot.help_command = None

    def _prefix(self, ctx):
        return getattr(ctx, "prefix", None) or "!"

    def _persona(self):
        return bot_persona(self.bot)

    def _format_persona_lines(self, name, *, active=False, header=True):
        cfg = personas.get_persona(name)
        info = prompts.prompt_info(cfg.prompt)
        lines = []
        if header:
            title = f"**Persona `{clip_text(cfg.name, 32)}`**"
            if active:
                title += " (active)"
            lines.append(title)
        lines.append(
            f"Prompt: `{clip_text(cfg.prompt, 64)}` v`{info.version}`"
        )
        lines.append(f"Voice: `{clip_text(cfg.voice, 64)}`")
        if cfg.model:
            lines.append(f"Model: `{clip_text(cfg.model, 128)}`")
        else:
            lines.append("Model: `LM Studio default`")
        lines.append(f"Timeout: `{cfg.timeout_s:g}s`")
        lines.append(f"Max spoken chars: `{cfg.max_spoken_chars}`")
        lines.append(f"Session mode: `{clip_text(cfg.session_mode, 24)}`")
        if cfg.workspace:
            lines.append(f"Workspace: `{clip_text(cfg.workspace, 128)}`")
        if cfg.label:
            lines.append(f"Label: `{clip_text(cfg.label, 64)}`")
        generation = cfg.generation
        parts = []
        if generation.temperature is not None:
            parts.append(f"temperature={generation.temperature:g}")
        if generation.max_tokens is not None:
            parts.append(f"max_tokens={generation.max_tokens}")
        if parts:
            lines.append("Generation: " + ", ".join(parts))
        return lines

    def _persona_config_field(self, cfg, field_name):
        if field_name == "temperature":
            return cfg.generation.temperature
        if field_name == "max_tokens":
            return cfg.generation.max_tokens
        return getattr(cfg, field_name, None)

    def _refresh_llm_config(self):
        llm_client = getattr(self.bot, "llm", None)
        refresh = getattr(llm_client, "refresh_config", None)
        if callable(refresh):
            try:
                refresh()
            except Exception as error:
                logger.warning(
                    "persona.llm_refresh_failed error=%s", type(error).__name__
                )

    def _uptime_seconds(self):
        started = getattr(self, "_started_monotonic", None)
        if started is not None:
            try:
                return max(0.0, time.monotonic() - started)
            except Exception:
                pass
        launch_time = getattr(self.bot, "launch_time", None)
        if launch_time is not None:
            try:
                return max(0.0, (discord.utils.utcnow() - launch_time).total_seconds())
            except Exception:
                pass
        return 0.0

    @staticmethod
    def _bool_method(obj, name):
        if obj is None:
            return None
        method = getattr(obj, name, None)
        if not callable(method):
            return None
        try:
            return bool(method())
        except Exception:
            return None

    def _voice_status(self, ctx=None):
        bot = self.bot
        session = getattr(bot, "voice_session", None)
        room = getattr(session, "room", None) if session is not None else None
        ctx_guild = getattr(ctx, "guild", None) if ctx is not None else None
        try:
            guild_id = int(
                getattr(room, "guild_id", None)
                or getattr(ctx_guild, "id", None)
                or config.GUILD_ID
                or 0
            )
        except (TypeError, ValueError):
            guild_id = 0
        try:
            channel_id = int(
                getattr(room, "channel_id", None)
                or server_config.get_voice_channel_id(guild_id)
                or config.VOICE_CHANNEL_ID
                or 0
            )
        except (TypeError, ValueError):
            channel_id = 0

        guild = None
        get_guild = getattr(bot, "get_guild", None)
        if callable(get_guild) and guild_id:
            try:
                guild = get_guild(guild_id)
            except Exception:
                guild = None
        if guild is None and ctx_guild is not None:
            try:
                ctx_guild_id = int(getattr(ctx_guild, "id", 0) or 0)
            except (TypeError, ValueError):
                ctx_guild_id = 0
            if not guild_id or ctx_guild_id == guild_id:
                guild = ctx_guild

        channel = None
        if guild is not None:
            get_channel = getattr(guild, "get_channel", None)
            if callable(get_channel) and channel_id:
                try:
                    channel = get_channel(channel_id)
                except Exception:
                    channel = None
        configured_name = getattr(channel, "name", None) if channel is not None else None
        configured_label = (
            f"#{configured_name}"
            if configured_name
            else (f"channel {channel_id}" if channel_id else "not configured")
        )
        guild_name = getattr(guild, "name", None) if guild is not None else None
        if guild is not None and channel is not None and guild_name:
            room_label = f"{guild_name} / {configured_label}"
        elif guild_id or channel_id:
            room_label = f"guild {guild_id or '?'} / channel {channel_id or '?'}"
        else:
            room_label = "not configured"

        client = getattr(guild, "voice_client", None) if guild is not None else None
        capture_client = getattr(session, "_capture_client", None) if session else None
        if client is None and capture_client is not None:
            client = capture_client
        if client is not None:
            connected = self._bool_method(client, "is_connected")
            if connected is None:
                connected = True
        else:
            connected = False
        client_channel = getattr(client, "channel", None) if client is not None else None
        channel_label = None
        if connected and client_channel is not None:
            name = getattr(client_channel, "name", None)
            current_id = getattr(client_channel, "id", None)
            channel_label = f"#{name}" if name else f"channel {current_id}"
        listening = self._bool_method(client, "is_listening")
        sink = getattr(session, "_sink", None) if session else None
        if listening is None:
            listening = sink is not None
        playing = self._bool_method(client, "is_playing")
        captures_audio = bool(getattr(session, "captures_audio", False)) if session else False
        capture_active = bool(captures_audio and sink is not None)
        listeners = None
        if channel is not None:
            members = getattr(channel, "members", None)
            if members is not None:
                try:
                    listeners = sum(
                        1 for member in members if not getattr(member, "bot", False)
                    )
                except Exception:
                    listeners = None
        return {
            "guild": guild,
            "channel": channel,
            "client": client,
            "room_label": room_label,
            "configured_channel_label": configured_label,
            "channel_label": channel_label,
            "connected": connected,
            "listening": listening,
            "playing": playing,
            "captures_audio": captures_audio,
            "capture_active": capture_active,
            "listeners": listeners,
            "guild_id": guild_id,
            "channel_id": channel_id,
        }

    def _discord_status(self, ctx=None):
        latency = getattr(self.bot, "latency", None)
        latency_ms = None
        try:
            if latency is not None and latency == latency:
                latency_ms = int(float(latency) * 1000)
        except (TypeError, ValueError):
            latency_ms = None
        connected = None
        is_closed = getattr(self.bot, "is_closed", None)
        if callable(is_closed):
            try:
                connected = not bool(is_closed())
            except Exception:
                connected = None
        if connected is None:
            ws = getattr(self.bot, "ws", None)
            if ws is not None:
                ws_closed = getattr(ws, "is_closed", None)
                if callable(ws_closed):
                    try:
                        connected = not bool(ws_closed())
                    except Exception:
                        connected = None
                elif hasattr(ws, "open"):
                    connected = bool(ws.open)
        return {
            "latency_ms": latency_ms,
            "connected": connected,
            "voice": self._voice_status(ctx),
        }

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

    @staticmethod
    def _is_hybrid(cmd):
        return getattr(cmd, "app_command", None) is not None

    def _slash_hint(self, cmd):
        if not self._is_hybrid(cmd):
            return None
        return f"/{getattr(cmd, 'name', '')}"

    def _format_help_entry(self, cmd, prefix):
        usage = _command_usage(cmd, prefix)
        doc = _command_doc(cmd)
        summary = doc.splitlines()[0].strip() if doc else ""
        lines = [f"**{usage}**"]
        if summary:
            lines.append(summary)
        extras = []
        slash = self._slash_hint(cmd)
        if slash:
            extras.append(f"slash: {slash}")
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
        lines = [
            f"**Help - Page {page}/{total_pages}** (prefix `{prefix}`; "
            "commands marked `slash:` also work as `/name`)"
        ]
        current_category = None
        for category, _name, cmd in entries[start : start + HELP_PAGE_SIZE]:
            if category != current_category:
                lines.append(f"\n__**{category}**__")
                current_category = category
            lines.append(self._format_help_entry(cmd, prefix))
        lines.append(
            f"\nUse `{prefix}help <page>` to page through commands, "
            f"`{prefix}help <command>` for details, or `/help` for slash commands. "
            "Prefix commands and aliases remain supported."
        )
        for chunk in split_message("\n".join(lines)):
            await ctx.send(chunk)

    async def _send_command_detail(self, ctx, cmd):
        prefix = getattr(ctx, "prefix", None) or "!"
        lines = [f"**{_command_usage(cmd, prefix)}**"]
        doc = _command_doc(cmd)
        if doc:
            lines.append(doc)
        slash = self._slash_hint(cmd)
        if slash:
            lines.append(f"Slash: `{slash}`")
        aliases = [alias for alias in getattr(cmd, "aliases", ()) if alias]
        if aliases:
            lines.append("Aliases: " + ", ".join(f"{prefix}{alias}" for alias in aliases))
        hints = _permission_hints(cmd)
        if hints:
            lines.append("Permissions: " + "; ".join(hints))
        for chunk in split_message("\n".join(lines)):
            await ctx.send(chunk)

    @commands.hybrid_command(
        name="help",
        aliases=["list", "commands"],
        description="Show commands by category, or details for one command.",
    )
    async def help(self, ctx, *, arg: str = None):
        """Show commands by category, with usage, aliases, slash equivalents and permission hints.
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

    @help.autocomplete("arg")
    async def help_autocomplete(self, interaction, current):
        try:
            names = sorted(
                {name for _cat, name, _cmd in self._help_entries()}
            )
        except Exception:
            names = []
        choices = [(name, name) for name in names] or [("help", "help")]
        await respond_autocomplete(interaction, filter_choices(choices, current))

    @commands.hybrid_command(
        name="health",
        aliases=["status"],
        description="Admin: show Redis, API, Whisper, worker, queue and voice health.",
    )
    @commands.has_permissions(manage_messages=True)
    async def health(self, ctx):
        """Admin: show Redis, API, Whisper, workers, TTS, queues, dead letters,
        Discord latency/connection and voice room status."""
        snapshot = await asyncio.to_thread(
            collect_infra_health, redis_client, tts_provider=TTS_PROVIDER
        )
        discord_info = self._discord_status(ctx)
        embed = build_health_embed(
            getattr(self.bot, "name", None) or "bot",
            snapshot,
            discord_info,
            format_uptime(self._uptime_seconds()),
        )
        active_persona = self._persona()
        try:
            persona_lines = [
                f"Active: `{clip_text(active_persona, 32)}`",
                *self._format_persona_lines(active_persona, header=False),
            ]
        except Exception as error:
            persona_lines = [
                f"Active: `{clip_text(active_persona, 32)}`",
                f"Config unavailable ({type(error).__name__})",
            ]
        embed.add_field(
            name="Persona",
            value=clip_text("\n".join(persona_lines), 1024),
            inline=False,
        )
        await ctx.send(embed=embed)

    async def _deadletters_view(self, ctx, queue_keys, page, prefix):
        try:
            data = await asyncio.to_thread(
                fetch_deadletter_page, redis_client, queue_keys, page
            )
        except Exception as error:
            logger.error("deadletters.read_failed error=%s", type(error).__name__)
            await ctx.send("Could not read the dead-letter queues right now.")
            return
        if data["total"] > 0 and page > data["total_pages"]:
            await ctx.send(
                f"Page {page} does not exist. There are {data['total_pages']} "
                f"page(s) ({data['total']} dead letter(s))."
            )
            return
        if data["total"] == 0 and page > 1:
            await ctx.send("No dead letters found.")
            return
        text = format_deadletter_page(data, prefix=prefix)
        for chunk in split_message(text):
            await ctx.send(chunk)

    async def _deadletters_action(self, ctx, parsed, prefix):
        mode = parsed["mode"]
        queue_keys = parsed["queues"]
        target = parsed["target"]
        persona = self._persona()
        try:
            plan = await asyncio.to_thread(
                build_deadletter_plan,
                redis_client,
                queue_keys,
                mode,
                target,
                persona,
            )
        except DeadLetterError as error:
            await ctx.send(str(error))
            return
        except Exception as error:
            logger.error(
                "deadletters.action_prepare_failed error=%s", type(error).__name__
            )
            await ctx.send("Could not read the dead-letter queues right now.")
            return
        if not plan["entries"]:
            if plan["skipped"]:
                skipped = plan["skipped"]
                reason = clip_text(skipped[0]["reason"], 160)
                await ctx.send(
                    f"Refused to {mode} {len(skipped)} dead letter(s): {reason}"
                )
            else:
                await ctx.send("No dead letters selected.")
            return

        queue_text = ", ".join(dead_queue_label(key) for key in queue_keys)
        if mode == "requeue":
            destinations = {}
            for entry in plan["entries"]:
                destination = entry["destination"]
                destinations[destination] = destinations.get(destination, 0) + 1
            destination_text = ", ".join(
                f"`{name}` ({count})" for name, count in sorted(destinations.items())
            )
            prompt = (
                f"Requeue {len(plan['entries'])} dead letter(s) from {queue_text} "
                f"to {destination_text}?"
            )
        else:
            prompt = (
                f"Purge {len(plan['entries'])} dead letter(s) from {queue_text}? "
                "This cannot be undone."
            )
        if plan["skipped"]:
            reason = clip_text(plan["skipped"][0]["reason"], 120)
            prompt += (
                f" Skipping {len(plan['skipped'])} unmappable entry(ies): {reason}."
            )
        if plan["truncated"]:
            prompt += (
                f" Selection was capped at {DEADLETTER_MAX_ACTION_ITEMS} entries."
            )

        async def perform():
            result = await asyncio.to_thread(
                execute_deadletter_plan, redis_client, plan
            )
            parts = []
            if mode == "requeue":
                if result["requeued"]:
                    moved = ", ".join(
                        f"`{name}` ({count})"
                        for name, count in sorted(result["destinations"].items())
                    )
                    parts.append(
                        f"Requeued {result['requeued']} dead letter(s) to {moved}."
                    )
                else:
                    parts.append("No dead letters were requeued.")
            else:
                if result["purged"]:
                    parts.append(f"Purged {result['purged']} dead letter(s).")
                else:
                    parts.append("No dead letters were purged.")
            if result["errors"]:
                kinds = ", ".join(sorted(set(result["errors"]))[:3])
                parts.append(f"{len(result['errors'])} failed ({kinds}).")
            if plan["skipped"]:
                parts.append(f"Skipped {len(plan['skipped'])} unmappable entry(ies).")
            return " ".join(parts)

        view = DeadLetterConfirmView(
            getattr(getattr(ctx, "author", None), "id", None), perform
        )
        message = await ctx.send(prompt, view=view)
        view.message = message

    @commands.command(name="deadletters")
    @commands.has_permissions(manage_messages=True)
    async def deadletters(self, ctx, *args):
        """Admin: inspect or act on dead-letter queues (failed STT/voice/speech jobs).
        View: `deadletters [whisper|response|speech|all] [page]` (5 per page).
        Actions (confirmed): `deadletters requeue <queue> <index|all>` and
        `deadletters purge <queue> <index|all>`."""
        prefix = self._prefix(ctx)
        try:
            parsed = parse_deadletter_args(args)
        except DeadLetterError as error:
            await ctx.send(
                f"{error} Usage: `{prefix}deadletters [queue] [page]`, "
                f"`{prefix}deadletters requeue <queue> <index|all>`, or "
                f"`{prefix}deadletters purge <queue> <index|all>`."
            )
            return
        if parsed["mode"] == "view":
            await self._deadletters_view(
                ctx, parsed["queues"], parsed["page"], prefix
            )
        else:
            await self._deadletters_action(ctx, parsed, prefix)

    def _collect_tts_voices(self, names):
        """Blocking: gather provider capabilities/voices (safe to run in a thread)."""
        results = []
        for name in names:
            entry = {
                "name": name,
                "available": True,
                "error": None,
                "capabilities": {},
                "voices": [],
            }
            try:
                provider = tts_pkg.get_provider(name)
                capabilities = getattr(provider, "capabilities", None)
                voices = getattr(provider, "voices", None)
                entry["capabilities"] = (
                    capabilities() if callable(capabilities) else {}
                )
                entry["voices"] = voices() if callable(voices) else []
            except Exception as error:
                entry["available"] = False
                entry["error"] = type(error).__name__
                metadata = tts_pkg.contract_provider_metadata(name)
                if metadata:
                    entry["capabilities"] = dict(metadata)
                    entry["voices"] = list(metadata.get("voices") or [])
            results.append(entry)
        issues = []
        active_available = any(
            entry["name"] == TTS_PROVIDER and entry["available"]
            for entry in results
        )
        if active_available:
            try:
                issues = tts_pkg.validate_persona_voices(TTS_PROVIDER)
            except Exception:
                issues = []
        return results, issues

    def _format_tts_voices(self, entries, issues, *, active_provider, provider_filtered):
        lines = [f"**TTS providers** (active: `{clip_text(active_provider, 32)}`)"]
        max_voices = 25 if provider_filtered else 12
        for entry in entries:
            caps = entry.get("capabilities") or {}
            voices = entry.get("voices") or []
            name = discord.utils.escape_mentions(str(entry.get("name", ""))[:64])
            label = discord.utils.escape_mentions(
                clip_text(str(caps.get("label") or name), 64)
            )
            if entry.get("available"):
                marker = " (active)" if entry.get("name") == active_provider else ""
                lines.append(f"\n**{name}** — {label}{marker}")
            else:
                error = discord.utils.escape_mentions(
                    clip_text(str(entry.get("error") or "unavailable"), 64)
                )
                lines.append(
                    f"\n**{name}** — {label} unavailable ({error})"
                )
                if not caps and not voices:
                    lines.append("  Set up this provider in configuration to use it.")
                    continue
            languages = caps.get("languages") or []
            language_text = ", ".join(
                discord.utils.escape_mentions(clip_text(str(item), 16))
                for item in languages[:8]
            ) or "n/a"
            speeds = caps.get("speeds") if isinstance(caps.get("speeds"), dict) else {}
            if speeds.get("supported"):
                speed_text = (
                    f"{speeds.get('min')}-{speeds.get('max')} "
                    f"(default {speeds.get('default')})"
                )
            else:
                speed_text = "unsupported"
            speaker_text = "yes" if caps.get("speaker") else "no"
            formats = caps.get("formats") or []
            format_text = ", ".join(str(item) for item in formats[:4]) or "n/a"
            lines.append(
                f"  Languages: {language_text} | Speeds: {speed_text} | "
                f"Speaker: {speaker_text} | Streaming: "
                f"{'yes' if caps.get('streaming') else 'no'} | Formats: {format_text}"
            )
            if not voices:
                lines.append("  Voices: none configured")
                continue
            lines.append(f"  Voices ({len(voices)}):")
            shown = 0
            for voice in voices[:max_voices]:
                if not isinstance(voice, dict):
                    continue
                voice_id = discord.utils.escape_mentions(
                    clip_text(str(voice.get("id") or ""), 48)
                )
                details = []
                for key in ("label", "language", "gender"):
                    value = voice.get(key)
                    if value and str(value) != voice_id:
                        details.append(
                            discord.utils.escape_mentions(
                                clip_text(str(value), 32)
                            )
                        )
                description = voice.get("description")
                suffix = f" — {', '.join(details)}" if details else ""
                if description:
                    suffix += f": {discord.utils.escape_mentions(clip_text(str(description), 80))}"
                lines.append(f"    `{voice_id}`{suffix}")
                shown += 1
            remaining = len(voices) - shown
            if remaining > 0:
                lines.append(f"    … {remaining} more voice(s)")
        if issues:
            lines.append("\n**Persona voice warnings**")
            for issue in issues[:5]:
                persona = discord.utils.escape_mentions(
                    clip_text(str(issue.get("persona", "")), 32)
                )
                voice = discord.utils.escape_mentions(
                    clip_text(str(issue.get("voice", "")), 64)
                )
                error_type = clip_text(str(issue.get("error_type", "")), 32)
                lines.append(
                    f"  `{persona}` voice `{voice}` invalid ({error_type})"
                )
        return "\n".join(lines)

    @commands.hybrid_command(
        name="voices",
        description="Show TTS providers, capabilities and available voices.",
    )
    async def voices(self, ctx, *, provider: str = None):
        """Show TTS providers, capabilities and available voices.
        Usage: `voices` (all providers) or `voices <provider>` (e.g. kokoro, piper)."""
        await maybe_defer(ctx)
        query = (provider or "").strip()
        known = await asyncio.to_thread(tts_pkg.available_provider_names)
        selected = None
        if query:
            selected = next(
                (name for name in known if name.lower() == query.lower()), None
            )
            if selected is None:
                shown = discord.utils.escape_mentions(clip_text(query, 64))
                available = ", ".join(f"`{name}`" for name in known[:16])
                await ctx.send(
                    f"Unknown TTS provider `{shown}`. Available: {available}.",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
            names = [selected]
        else:
            names = known
        try:
            entries, issues = await asyncio.to_thread(self._collect_tts_voices, names)
        except Exception as error:
            logger.error("voices.collect_failed error=%s", type(error).__name__)
            await ctx.send(
                "Could not inspect TTS providers right now.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if not entries:
            await ctx.send(
                "No TTS providers are configured.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        text = self._format_tts_voices(
            entries,
            issues,
            active_provider=TTS_PROVIDER,
            provider_filtered=selected is not None,
        )
        for chunk in split_message(text):
            await ctx.send(
                chunk, allowed_mentions=discord.AllowedMentions.none()
            )

    @voices.autocomplete("provider")
    async def voices_autocomplete(self, interaction, current):
        try:
            names = await asyncio.to_thread(tts_pkg.available_provider_names)
        except Exception:
            names = []
        await respond_autocomplete(
            interaction, filter_choices([(name, name) for name in names], current)
        )

    @commands.hybrid_command(description="Show Discord gateway latency and response timing.")
    async def ping(self, ctx):
        """Show Discord gateway latency and command response timing."""
        started = time.perf_counter()
        latency = getattr(self.bot, "latency", None)
        try:
            gateway = (
                f"{float(latency) * 1000:.0f}ms"
                if latency is not None and latency == latency
                else "n/a"
            )
        except (TypeError, ValueError):
            gateway = "n/a"
        elapsed_ms = (time.perf_counter() - started) * 1000
        await ctx.send(
            f"Pong! Gateway: {gateway} | Response: {elapsed_ms:.1f}ms"
        )

    @commands.hybrid_command(
        name="persona",
        aliases=["personas"],
        description="Admin: inspect or update per-persona runtime configuration.",
    )
    @_admin_or_owner_check()
    async def persona(
        self,
        ctx,
        action: str = "list",
        name: str = None,
        field: str = None,
        value: str = None,
    ):
        """Admin: inspect or update per-persona runtime configuration.
        Usage: `persona` (list all), `persona show [name]`, `persona reload`,
        `persona set <name> <field> <value>`.
        Shows prompt version, voice, model, timeout, max spoken chars and
        session mode. `persona set` applies an in-memory override only; it is
        not written to disk and `persona reload` or a restart restores the
        tracked personas.toml defaults."""
        prefix = self._prefix(ctx)
        fallback = [action, name, field, value]
        tokens = prefix_tokens(ctx, fallback)
        if not tokens or not str(tokens[0]).strip():
            tokens = []
        active = self._persona()
        action = tokens[0].lower() if tokens else "list"

        if action in ("list", "status", "", "personas"):
            try:
                blocks = [
                    "\n".join(
                        self._format_persona_lines(name, active=(name == active))
                    )
                    for name in personas.list_personas()
                ]
                text = "\n\n".join(blocks) or "No personas configured."
            except (personas.PersonaConfigError, personas.PersonaNotFoundError) as error:
                await ctx.send(f"Persona config error: {clip_text(error, 300)}")
                return
            for chunk in split_message(text):
                await ctx.send(chunk)
            return

        if action in ("show", "get"):
            if len(tokens) > 2:
                await ctx.send(f"Usage: `{prefix}persona show [name]`")
                return
            target = tokens[1].lower() if len(tokens) == 2 else active
            try:
                lines = self._format_persona_lines(target, active=(target == active))
            except (personas.PersonaConfigError, personas.PersonaNotFoundError) as error:
                await ctx.send(f"Persona config error: {clip_text(error, 300)}")
                return
            await ctx.send("\n".join(lines))
            return

        if action == "reload":
            if len(tokens) > 1:
                await ctx.send(f"Usage: `{prefix}persona reload`")
                return
            try:
                prompts.reload_prompts()
                personas.reload_personas()
                self._refresh_llm_config()
                lines = ["Persona configuration and prompts reloaded."]
                try:
                    prompt_name = personas.get_persona(active).prompt
                    info = prompts.prompt_info(prompt_name)
                    lines.append(
                        f"Active prompt: `{clip_text(prompt_name, 64)}` v`{info.version}`"
                    )
                except (personas.PersonaConfigError, FileNotFoundError, ValueError):
                    pass
            except (personas.PersonaConfigError, personas.PersonaNotFoundError, OSError, ValueError) as error:
                await ctx.send(f"Persona reload failed: {clip_text(error, 300)}")
                return
            await ctx.send("\n".join(lines))
            return

        if action == "set":
            if len(tokens) < 4:
                await ctx.send(
                    f"Usage: `{prefix}persona set <name> <field> <value>`"
                )
                return
            name = tokens[1]
            field_name = tokens[2]
            value = " ".join(tokens[3:])
            try:
                updated = personas.set_persona_field(name, field_name, value)
                self._refresh_llm_config()
            except (personas.PersonaConfigError, personas.PersonaNotFoundError) as error:
                await ctx.send(f"Could not set persona: {clip_text(error, 300)}")
                return
            effective = self._persona_config_field(
                updated, field_name.strip().lower()
            )
            shown = "unset" if effective is None else clip_text(effective, 100)
            await ctx.send(
                f"Set `{clip_text(updated.name, 32)}` `{clip_text(field_name, 32)}` "
                f"to `{shown}` (in-memory only; not saved — `{prefix}persona reload` "
                "or a restart restores personas.toml defaults)."
            )
            return

        await ctx.send(
            f"Unknown persona action `{clip_text(action, 32)}`. "
            f"Usage: `{prefix}persona`, `{prefix}persona show [name]`, "
            f"`{prefix}persona reload`, `{prefix}persona set <name> <field> <value>`."
        )

    @persona.autocomplete("action")
    async def persona_action_autocomplete(self, interaction, current):
        options = ("list", "show", "reload", "set")
        await respond_autocomplete(
            interaction, filter_choices([(o, o) for o in options], current)
        )

    @persona.autocomplete("name")
    async def persona_name_autocomplete(self, interaction, current):
        try:
            names = personas.list_personas()
        except Exception:
            names = []
        await respond_autocomplete(
            interaction, filter_choices([(n, n) for n in names], current)
        )

    @persona.autocomplete("field")
    async def persona_field_autocomplete(self, interaction, current):
        fields = (
            "prompt",
            "voice",
            "model",
            "workspace",
            "timeout_s",
            "max_spoken_chars",
            "session_mode",
            "label",
            "temperature",
            "max_tokens",
        )
        await respond_autocomplete(
            interaction, filter_choices([(f, f) for f in fields], current)
        )

    @commands.hybrid_command(
        name="about",
        aliases=["version"],
        description="Show bot name, persona, prefix, version and runtime information.",
    )
    async def about(self, ctx):
        """Show bot name, persona, prefix, version and runtime information."""
        bot = self.bot
        persona = self._persona()
        version = (
            os.getenv("BOT_VERSION")
            or os.getenv("DORF_VERSION")
            or os.getenv("VERSION")
            or "0.1.0"
        ).strip() or "0.1.0"
        description = {
            "derf": "Derf, the DORF dwarf bot.",
            "nic": "Nic, the DORF companion bot.",
        }.get(persona, "DORF Discord bot.")
        lines = [
            f"**{clip_text(getattr(bot, 'name', None) or 'bot', 80)}** — {description}",
            f"Persona: `{persona}` | Prefix: `{self._prefix(ctx)}`",
            f"Version: `{clip_text(version, 32)}`",
            f"Python: `{platform.python_version()}` | "
            f"discord.py: `{discord.__version__}`",
            f"Uptime: {format_uptime(self._uptime_seconds())}",
        ]
        await ctx.send("\n".join(lines))

    @commands.hybrid_command(description="Show how long this bot process has been running.")
    async def uptime(self, ctx):
        """Displays the bot's uptime."""
        await ctx.send(f"Uptime: {format_uptime(self._uptime_seconds())}")

    def _voice_state_text(self, voice):
        if voice.get("connected"):
            state = "connected"
            if voice.get("channel_label"):
                state += f" in {voice['channel_label']}"
        else:
            state = "not connected"
        parts = [state]
        if voice.get("listening") is not None:
            parts.append("listening" if voice["listening"] else "not listening")
        if voice.get("playing") is not None:
            parts.append("playing" if voice["playing"] else "not playing")
        if voice.get("capture_active"):
            parts.append("capture active")
        elif voice.get("captures_audio"):
            parts.append("capture inactive")
        else:
            parts.append("capture disabled")
        return ", ".join(parts)

    @commands.hybrid_command(
        description="Show the configured/current voice room and each bot's connection status."
    )
    async def check_bots(self, ctx):
        """Show the configured/current voice room and each bot's connected,
        listening, playing and capture status."""
        voice = self._voice_status(ctx)
        lines = [
            "**Voice status**",
            f"Configured room: {voice['room_label']}",
        ]
        if voice["channel"] is not None:
            listeners = voice.get("listeners")
            listener_text = (
                f"{listeners} human listener(s)" if listeners is not None else "listeners n/a"
            )
            lines.append(
                f"Configured channel: {voice['configured_channel_label']} ({listener_text})"
            )
        else:
            lines.append(
                f"Configured channel: {voice['configured_channel_label']} (not found)"
            )
        self_name = clip_text(
            getattr(self.bot, "name", None)
            or getattr(getattr(self.bot, "user", None), "name", None)
            or "this bot",
            40,
        )
        lines.append(f"**{self_name}** (this bot): {self._voice_state_text(voice)}")

        channel = voice["channel"]
        members = getattr(channel, "members", None) if channel is not None else None
        if members:
            bot_members = [member for member in members if getattr(member, "bot", False)]
            self_id = getattr(getattr(self.bot, "user", None), "id", None)
            shown = 0
            for member in bot_members:
                if shown >= 10:
                    lines.append("… more bots omitted")
                    break
                member_id = getattr(member, "id", None)
                if self_id is not None and member_id == self_id:
                    continue
                name = clip_text(
                    getattr(member, "display_name", None)
                    or getattr(member, "name", None)
                    or "bot",
                    40,
                )
                member_voice = getattr(member, "voice", None)
                member_channel = getattr(member_voice, "channel", None)
                channel_name = getattr(member_channel, "name", None)
                location = f"#{channel_name}" if channel_name else "voice"
                lines.append(
                    f"**{name}**: in {location} (state unavailable from this bot)"
                )
                shown += 1
            if not bot_members:
                lines.append("No bots found in the configured voice channel.")
        else:
            lines.append("No bots found in the configured voice channel.")
        for chunk in split_message("\n".join(lines)):
            await ctx.send(chunk)

    async def _resolve_summarize_input(self, ctx, text):
        if text is not None and str(text).strip():
            return str(text).strip()
        message = getattr(ctx, "message", None)
        if message is None:
            return None
        referenced = getattr(message, "referenced_message", None)
        if referenced is None:
            reference = getattr(message, "reference", None)
            reference_id = getattr(reference, "message_id", None) if reference else None
            channel = getattr(ctx, "channel", None)
            fetch_message = getattr(channel, "fetch_message", None)
            if reference_id and callable(fetch_message):
                try:
                    referenced = await fetch_message(reference_id)
                except Exception as error:
                    logger.info(
                        "summarize.reply_fetch_failed error=%s", type(error).__name__
                    )
                    return None
        if referenced is None:
            return None
        content = getattr(referenced, "content", None)
        if isinstance(content, str) and content.strip():
            return content.strip()
        return None

    @commands.hybrid_command(
        name="summarize",
        aliases=["summary", "tldr"],
        description="Summarize text, a replied-to message, or a URL.",
    )
    async def summarize(self, ctx, *, text: str = None):
        """Summarize text, a replied-to message, or a URL.
        Examples: `summarize <text>`, reply to a message with `summarize`,
        or `summarize https://example.com/article`."""
        prefix = self._prefix(ctx)
        await maybe_defer(ctx)
        source = await self._resolve_summarize_input(ctx, text)
        if not source:
            await ctx.send(
                "Nothing to summarize. Provide text, reply to a message, or give a URL. "
                f"Usage: `{prefix}summarize <text|url>`"
            )
            return
        candidate = source.strip()
        if candidate.startswith("<") and candidate.endswith(">"):
            candidate = candidate[1:-1].strip()
        if _looks_like_url(candidate):
            try:
                fetched = await asyncio.wait_for(
                    asyncio.to_thread(_fetch_readable_url, candidate),
                    timeout=SUMMARIZE_FETCH_TIMEOUT_S,
                )
            except Exception as error:
                logger.warning(
                    "summarize.fetch_failed error=%s", type(error).__name__
                )
                await ctx.send("Could not fetch that URL. Check the link and try again.")
                return
            content = (fetched or "").strip()
            if not content:
                await ctx.send("Could not extract readable text from that URL.")
                return
        else:
            content = candidate
        if not content:
            await ctx.send("There is no text to summarize.")
            return
        if len(content) > SUMMARIZE_MAX_CHARS:
            await ctx.send(
                f"That text is too long to summarize ({len(content)} characters; "
                f"max {SUMMARIZE_MAX_CHARS}). Try a shorter excerpt or a link."
            )
            return
        try:
            summary = await lms.summarize(content, None)
        except Exception as error:
            logger.error(
                "summarize.failed chars=%s error=%s",
                len(content),
                type(error).__name__,
            )
            await ctx.send(
                "Summarization failed — LM Studio may be down or misconfigured."
            )
            return
        if not isinstance(summary, str) or not summary.strip():
            await ctx.send("I couldn't produce a summary for that.")
            return
        for chunk in split_message(summary.strip()):
            await ctx.send(chunk)

    @commands.hybrid_command(
        name="errors",
        aliases=["logerrors"],
        description="Admin: summarize recent ERROR/CRITICAL log events (metadata only).",
    )
    @commands.has_permissions(manage_messages=True)
    async def errors(self, ctx, limit: int = 10):
        """Admin: summarize recent ERROR/CRITICAL log events (metadata only).
        Use `errors <1-20>` to bound the number of event groups shown."""
        limit = max(1, min(int(limit or 10), 20))
        digest = await asyncio.to_thread(recent_error_digest, max_groups=limit)
        if not digest["total_lines"]:
            await ctx.send("No recent ERROR/CRITICAL log events found.")
            return
        lines = [
            f"**Recent errors** — {digest['total_lines']} matching log line(s), "
            f"{len(digest['groups'])} event group(s)"
        ]
        for group in digest["groups"]:
            last_seen = group.get("last_seen") or "?"
            lines.append(
                f"`{group['count']}x` **{group['event']}** "
                f"({group['level']}, {group['logger']}, last {last_seen})"
            )
        lines.append("Only event tokens are shown; prompts and payloads are omitted.")
        for chunk in split_message("\n".join(lines)):
            await ctx.send(chunk)

    @commands.hybrid_command(description="Send a random image from the frieren directory.")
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

    @commands.hybrid_command(description="Send the URL to spackmarne.com.")
    async def marne(self, ctx):
        """send the url to spackmarne.com"""
        await ctx.send("<https://spackmarne.com>")

    @commands.hybrid_command(
        name="roll",
        aliases=["r"],
        description="Roll dice using standard notation (e.g. d20, 2d6+3).",
    )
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

    @roll_dice.autocomplete("dice_notation")
    async def roll_dice_autocomplete(self, interaction, current):
        await respond_autocomplete(
            interaction,
            filter_choices(
                [(notation, notation) for notation in DICE_NOTATIONS], current
            ),
        )


async def setup(bot):
    await bot.add_cog(MiscCog(bot))
    logger.info("MISC Cog loaded successfully.")
