"""Voice operations admin and user controls for both bots.

Both Discord bots load this cog, so ``!voice`` (Derf) and ``#voice`` (Nic)
work with their own prefixes. Admin subcommands require Manage Messages or the
configured ``OWNER_DISCORD_ID`` and are restricted to the configured guild when
one is set. Per-user opt-out and transcript browsing are available to everyone;
non-admins only see their own transcripts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os

import discord
from discord import app_commands
from discord.ext import commands

from bot import config, constants, personas, voice_ops
from bot.guild_scope import configured_guild_id
from bot.notes import neutralize_mentions
from bot.redis_client import redis_client
from bot.slash import (
    VOICE_SUBCOMMANDS,
    filter_choices,
    maybe_defer,
    respond_autocomplete,
)
from bot.utilities import split_message

logger = logging.getLogger(__name__)

TRANSCRIPT_PAGE_SIZE = 10

_VOICE_HELP = """Manage voice connection, relay and transcripts.
Admin (`Manage Messages` or owner): `status`/`state`, `join`, `leave`, `skip`,
`pause`, `resume`, `mute [on|off|toggle]`, `relay [on|off|toggle]`,
`config [show|get <key>|set <key> <value>|reset <key>]`, `metrics`.
Everyone: `optout [on|off|status]` (or `unmute`), `transcripts [page]`.
Examples: `{prefix}voice status`, `{prefix}voice skip`, `{prefix}voice optout on`,
`{prefix}voice transcripts 2`.
"""


def _prefix(ctx) -> str:
    return str(getattr(ctx, "prefix", None) or "!")


def _clip(value, limit: int = 200) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1] + "…"


def _safe_text(value, limit: int = 200) -> str:
    return _clip(neutralize_mentions(str(value or "")), limit)


def _int_id(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _has_manage_messages(ctx) -> bool:
    author = getattr(ctx, "author", None)
    perms = getattr(author, "guild_permissions", None)
    if isinstance(perms, dict):
        return bool(perms.get("manage_messages", False))
    return bool(getattr(perms, "manage_messages", False))


def _is_admin(ctx) -> bool:
    author = getattr(ctx, "author", None)
    author_id = getattr(author, "id", None)
    if config.discord_diagnostics_allowed(author_id):
        return True
    return _has_manage_messages(ctx)


def _parse_toggle(current: bool, raw: str) -> bool:
    text = str(raw or "").strip().lower()
    if text in ("", "toggle"):
        return not current
    if text in ("on", "true", "1", "yes", "enable", "enabled"):
        return True
    if text in ("off", "false", "0", "no", "disable", "disabled"):
        return False
    raise ValueError("Use on, off, or toggle.")


def _channel_label(channel, channel_id: int) -> str:
    name = getattr(channel, "name", None)
    if name:
        return f"#{_safe_text(name, 64)} ({channel_id})"
    return f"channel {channel_id}"


def _guild_label(guild, guild_id: int) -> str:
    name = getattr(guild, "name", None)
    if name:
        return f"{_safe_text(name, 64)} ({guild_id})"
    return f"guild {guild_id}"


def _persona_audio_info(bot) -> dict[str, str]:
    persona = str(getattr(bot, "persona", "") or "derf").strip().lower()
    cfg = None
    try:
        cfg = personas.get_persona(persona)
    except Exception:
        cfg = None
    provider = str(getattr(constants, "TTS_PROVIDER", "") or "kokoro")
    fallback_voice = (
        getattr(constants, "TTS_VOICE_NICOLE", "af_nicole")
        if persona == "nic"
        else getattr(constants, "TTS_VOICE", "am_adam")
    )
    voice = getattr(cfg, "voice", None) or fallback_voice
    model = getattr(cfg, "model", None) or "LM Studio default"
    language = os.getenv("VOICE_LANGUAGE", "en").strip() or "en"
    return {
        "persona": persona,
        "provider": provider,
        "voice": str(voice),
        "model": str(model),
        "language": language,
    }


async def _redis_len(name: str) -> str:
    try:
        return str(await asyncio.to_thread(redis_client.llen, name))
    except Exception as exc:
        logger.warning("voice_admin.redis_len_failed error=%s", type(exc).__name__)
        return "?"


async def _redis_get(name: str):
    try:
        return await asyncio.to_thread(redis_client.get, name)
    except Exception as exc:
        logger.warning("voice_admin.redis_get_failed error=%s", type(exc).__name__)
        return None


def _json_field(raw, key: str) -> str:
    if not isinstance(raw, (str, bytes, bytearray)):
        return ""
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return ""
    if isinstance(data, dict) and isinstance(data.get(key), str):
        return _safe_text(data[key], 80)
    return ""


class VoiceAdminCog(commands.Cog):
    def __init__(self, bot, db_path=None, transcripts_db_path=None):
        self.bot = bot
        self.db_path = db_path
        self.transcripts_db_path = transcripts_db_path
        prefix = getattr(bot, "command_prefix", None)
        if not isinstance(prefix, str) or not prefix:
            prefix = "!"
        self.voice.help = _VOICE_HELP.format(prefix=prefix)

    async def _send(self, ctx, text: str) -> None:
        for chunk in split_message(str(text or "")):
            await ctx.send(chunk, allowed_mentions=discord.AllowedMentions.none())

    def _admin_error(self, ctx, action: str) -> str | None:
        prefix = _prefix(ctx)
        if not _is_admin(ctx):
            return (
                "You need the Manage Messages permission (or be the configured "
                f"owner) to use `{prefix}voice {action}`."
            )
        guild = getattr(ctx, "guild", None)
        if guild is None:
            return "That command only works in a server."
        configured = configured_guild_id()
        if configured is not None and _int_id(getattr(guild, "id", None)) != configured:
            return "Voice controls are restricted to the configured server."
        return None

    async def _session(self):
        return getattr(self.bot, "voice_session", None)

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------

    async def _status_text(self, ctx) -> str:
        session = await self._session()
        room = getattr(session, "room", None)
        guild_id = _int_id(getattr(room, "guild_id", None))
        channel_id = _int_id(getattr(room, "channel_id", None))

        guild = None
        channel = None
        client = None
        get_guild = getattr(self.bot, "get_guild", None)
        if callable(get_guild) and guild_id > 0:
            try:
                guild = get_guild(guild_id)
            except Exception:
                guild = None
        if guild is not None and channel_id > 0:
            get_channel = getattr(guild, "get_channel", None)
            if callable(get_channel):
                try:
                    channel = get_channel(channel_id)
                except Exception:
                    channel = None
            client = getattr(guild, "voice_client", None)

        connected = False
        if client is not None and callable(getattr(client, "is_connected", None)):
            try:
                connected = bool(client.is_connected())
            except Exception:
                connected = False
        listening = bool(session is not None and getattr(session, "_sink", None) is not None)
        active_speech = getattr(session, "active_speech", None)
        playing = bool(active_speech is not None)
        if not playing and client is not None and callable(getattr(client, "is_playing", None)):
            try:
                playing = bool(client.is_playing())
            except Exception:
                playing = False

        paused = False
        is_paused = getattr(session, "is_paused", False)
        if callable(is_paused):
            try:
                paused = bool(is_paused())
            except Exception:
                paused = False
        else:
            paused = bool(is_paused)

        muted = await asyncio.to_thread(voice_ops.get_muted, db_path=self.db_path)
        relay_enabled, relay_source = await asyncio.to_thread(
            voice_ops.get_setting_with_source,
            "relay_enabled",
            db_path=self.db_path,
        )
        metrics = await asyncio.to_thread(voice_ops.get_metrics, db_path=self.db_path)
        settings = await asyncio.to_thread(
            voice_ops.describe_settings, db_path=self.db_path
        )
        setting_map = {item["key"]: item for item in settings}
        audio_info = _persona_audio_info(self.bot)
        capture_persona = str(getattr(config, "CAPTURE_PERSONA", "derf") or "derf")
        capture_active = bool(session is not None and getattr(session, "captures_audio", False))

        queue_names = (
            ("whisper", constants.WHISPER_QUEUE),
            ("inflight", constants.WHISPER_INFLIGHT_QUEUE),
            ("resp:derf", constants.VOICE_RESPONSE_QUEUE),
            ("resp:nic", constants.VOICE_NIC_RESPONSE_QUEUE),
            ("audio:derf", constants.DERF_AUDIO_QUEUE),
            ("audio:nic", constants.NIC_AUDIO_QUEUE),
            ("play:derf", constants.DERF_PLAYBACK_QUEUE),
            ("play:nic", constants.NIC_PLAYBACK_QUEUE),
            ("ctrl:derf", constants.VOICE_CONTROL_DERF_QUEUE),
            ("ctrl:nic", constants.VOICE_CONTROL_NIC_QUEUE),
        )
        depths = await asyncio.gather(
            *(_redis_len(name) for _label, name in queue_names)
        )
        queue_text = " ".join(
            f"{label}={depth}" for (label, _name), depth in zip(queue_names, depths)
        )

        ready_key = f"{constants.TTS_READY_KEY_PREFIX}:{audio_info['provider']}"
        error_key = f"{constants.TTS_ERROR_KEY_PREFIX}:{audio_info['provider']}"
        ready_raw = await _redis_get(ready_key)
        error_raw = await _redis_get(error_key)
        ready_state = "present" if ready_raw is not None else "absent"
        error_type = _json_field(error_raw, "error_type")
        error_state = "none" if error_raw is None else (error_type or "present")

        trace_text = "idle"
        if active_speech is not None:
            trace_text = f"trace `{_safe_text(active_speech.trace_id, 48)}`"
            age_fn = getattr(session, "active_playback_age_s", None)
            if callable(age_fn):
                try:
                    age = age_fn()
                except Exception:
                    age = None
                if age is not None:
                    trace_text += f" age={age:.1f}s"

        wake_derf = ",".join(
            await asyncio.to_thread(voice_ops.effective_wake_names, "derf", db_path=self.db_path)
        )
        wake_nic = ",".join(
            await asyncio.to_thread(voice_ops.effective_wake_names, "nic", db_path=self.db_path)
        )
        metric_text = (
            " ".join(f"{name}={count}" for name, count in metrics.items())
            or "none"
        )
        ttl_value = setting_map.get("session_ttl_s", {}).get("value", "60")
        speech_age = setting_map.get("speech_max_age_s", {}).get("value", "300")
        barge_info = setting_map.get("barge_in_mode", {})
        barge_mode = barge_info.get("value", voice_ops.BARGE_IN_MODE_DEFAULT)
        barge_source = barge_info.get("source", "default")

        lines = [
            f"**Voice status — {_safe_text(getattr(self.bot, 'name', 'bot'), 64)}**",
            (
                f"State: connected={'yes' if connected else 'no'} | "
                f"listening={'yes' if listening else 'no'} | "
                f"playing={'yes' if playing else 'no'} | playback={trace_text}"
            ),
            (
                f"Room: {_guild_label(guild, guild_id)} / "
                f"{_channel_label(channel, channel_id)}"
            ),
            (
                f"Capture: persona `{capture_persona}` "
                f"(active={'yes' if capture_active else 'no'}) | "
                f"paused={'yes' if paused else 'no'}"
            ),
            (
                f"Controls: muted={'on' if muted else 'off'} | "
                f"relay={'on' if relay_enabled == 'true' else 'off'} ({relay_source}) | "
                f"barge_in={_clip(barge_mode, 32)} ({barge_source})"
            ),
            (
                f"TTS: provider `{_safe_text(audio_info['provider'], 48)}` | "
                f"voice `{_safe_text(audio_info['voice'], 64)}` | "
                f"ready={ready_state} | error={error_state}"
            ),
            f"Queues: {_clip(queue_text, 300)}",
            (
                f"Settings: session_ttl={_clip(ttl_value, 16)}s | "
                f"speech_max_age={_clip(speech_age, 16)}s | "
                f"barge_in_mode={_clip(barge_mode, 32)} | "
                f"wake_derf={_clip(wake_derf, 100)} | "
                f"wake_nic={_clip(wake_nic, 100)}"
            ),
            (
                f"Persona: model=`{_safe_text(audio_info['model'], 100)}` | "
                f"language=`{_safe_text(audio_info['language'], 32)}`"
            ),
            f"Metrics: {_clip(metric_text, 400)}",
        ]
        return "\n".join(lines)

    async def _cmd_status(self, ctx, action: str):
        error = self._admin_error(ctx, action)
        if error:
            await self._send(ctx, error)
            return
        try:
            text = await self._status_text(ctx)
        except Exception as exc:
            logger.warning("voice_admin.status_failed error=%s", type(exc).__name__)
            await self._send(ctx, "Could not read voice status right now.")
            return
        await self._send(ctx, text)

    # ------------------------------------------------------------------
    # Connection / playback controls
    # ------------------------------------------------------------------

    async def _cmd_join(self, ctx):
        error = self._admin_error(ctx, "join")
        if error:
            await self._send(ctx, error)
            return
        session = await self._session()
        if session is None:
            await self._send(ctx, "Voice session is unavailable.")
            return
        try:
            client = await session.join()
        except Exception as exc:
            logger.warning("voice_admin.join_failed error=%s", type(exc).__name__)
            client = None
        if client is None:
            await self._send(
                ctx,
                "Could not join the configured voice channel (missing channel or session closed).",
            )
            return
        channel = getattr(client, "channel", None)
        room = getattr(session, "room", None)
        channel_id = _int_id(getattr(room, "channel_id", None))
        await self._send(ctx, f"Joined voice {_channel_label(channel, channel_id)}.")

    async def _cmd_leave(self, ctx):
        error = self._admin_error(ctx, "leave")
        if error:
            await self._send(ctx, error)
            return
        session = await self._session()
        if session is None:
            await self._send(ctx, "Voice session is unavailable.")
            return
        try:
            disconnected = await session.leave()
        except Exception as exc:
            logger.warning("voice_admin.leave_failed error=%s", type(exc).__name__)
            await self._send(ctx, "Could not leave the voice channel right now.")
            return
        if disconnected:
            await self._send(ctx, "Left the voice channel.")
        else:
            await self._send(ctx, "Not connected; capture and playback are detached.")

    async def _cmd_skip(self, ctx):
        error = self._admin_error(ctx, "skip")
        if error:
            await self._send(ctx, error)
            return
        session = await self._session()
        if session is None:
            await self._send(ctx, "Voice session is unavailable.")
            return
        room = getattr(session, "room", None)
        if _int_id(getattr(room, "guild_id", None)) <= 0 or _int_id(
            getattr(room, "channel_id", None)
        ) <= 0:
            await self._send(ctx, "Voice room is not configured.")
            return
        try:
            stopped = await session.skip()
        except Exception as exc:
            logger.warning("voice_admin.skip_failed error=%s", type(exc).__name__)
            await self._send(ctx, "Could not skip voice playback right now.")
            return
        await asyncio.to_thread(
            voice_ops.increment_metric,
            "skip_commands",
            db_path=self.db_path,
        )
        if stopped:
            await self._send(ctx, "Stopped current playback and cancelled older queued speech.")
        else:
            await self._send(ctx, "No active playback; cancelled older queued speech.")

    async def _cmd_pause(self, ctx, *, resume: bool = False):
        action = "resume" if resume else "pause"
        error = self._admin_error(ctx, action)
        if error:
            await self._send(ctx, error)
            return
        session = await self._session()
        if session is None:
            await self._send(ctx, "Voice session is unavailable.")
            return
        try:
            is_paused = getattr(session, "is_paused", False)
            was_paused = bool(is_paused() if callable(is_paused) else is_paused)
            if resume:
                session.resume()
            else:
                session.pause()
        except Exception as exc:
            logger.warning(
                "voice_admin.%s_failed error=%s", action, type(exc).__name__
            )
            await self._send(ctx, f"Could not {action} voice playback right now.")
            return
        await asyncio.to_thread(
            voice_ops.increment_metric,
            "resume_commands" if resume else "pause_commands",
            db_path=self.db_path,
        )
        if resume:
            if not was_paused:
                await self._send(ctx, "Voice playback was not paused; it is running.")
            else:
                await self._send(ctx, "Resumed voice playback.")
        else:
            if was_paused:
                await self._send(ctx, "Voice playback is already paused.")
            else:
                await self._send(
                    ctx,
                    "Paused voice playback; new speech waits until `voice resume`.",
                )

    async def _cmd_toggle_setting(self, ctx, key: str, label: str, raw: str):
        action = "mute" if key == "muted" else "relay"
        error = self._admin_error(ctx, action)
        if error:
            await self._send(ctx, error)
            return
        current = await asyncio.to_thread(voice_ops.get_setting, key, db_path=self.db_path)
        try:
            new_value = _parse_toggle(current == "true", raw)
        except ValueError:
            await self._send(
                ctx,
                f"Usage: `{_prefix(ctx)}voice {action} [on|off|toggle]`",
            )
            return
        try:
            await asyncio.to_thread(
                voice_ops.set_setting,
                key,
                "true" if new_value else "false",
                updated_by=getattr(getattr(ctx, "author", None), "id", None),
                db_path=self.db_path,
            )
        except Exception as exc:
            logger.warning(
                "voice_admin.%s_failed error=%s", action, type(exc).__name__
            )
            await self._send(ctx, f"Could not update {label} right now.")
            return
        session = await self._session()
        if key == "muted" and new_value and session is not None:
            stop_active = getattr(session, "stop_active_playback", None)
            if callable(stop_active):
                try:
                    stop_active()
                except Exception:
                    pass
        if key == "muted":
            await self._send(ctx, f"Global voice mute: {'ON' if new_value else 'OFF'}.")
        else:
            await self._send(
                ctx, f"Text-to-voice relay: {'ON' if new_value else 'OFF'}."
            )

    # ------------------------------------------------------------------
    # Config / metrics
    # ------------------------------------------------------------------

    async def _cmd_config(self, ctx, rest: str):
        error = self._admin_error(ctx, "config")
        if error:
            await self._send(ctx, error)
            return
        raw = str(rest or "").strip()
        parts = raw.split(None, 2)
        sub = parts[0].lower() if parts else "show"
        audio_info = _persona_audio_info(self.bot)
        prefix = _prefix(ctx)

        if sub in ("show", "list", ""):
            try:
                settings = await asyncio.to_thread(
                    voice_ops.describe_settings, db_path=self.db_path
                )
            except Exception as exc:
                logger.warning("voice_admin.config_show_failed error=%s", type(exc).__name__)
                await self._send(ctx, "Could not load voice configuration right now.")
                return
            lines = [
                f"**Voice configuration — {_safe_text(getattr(self.bot, 'name', 'bot'), 64)}**"
            ]
            for item in settings:
                value = item["value"] or "(empty)"
                lines.append(
                    f"`{item['key']}` = `{_clip(value, 128)}` "
                    f"[{item['source']}; default {item['default'] or '(empty)'}]"
                )
                lines.append(f"  {_clip(item['description'], 160)}")
            lines.append("Read-only persona/TTS values:")
            lines.append(
                f"- persona `{audio_info['persona']}` model: "
                f"`{_safe_text(audio_info['model'], 128)}`"
            )
            lines.append(
                f"- provider `{_safe_text(audio_info['provider'], 48)}` | "
                f"voice `{_safe_text(audio_info['voice'], 64)}` | "
                f"language `{_safe_text(audio_info['language'], 32)}`"
            )
            lines.append(
                f"Use `{prefix}voice config set <key> <value>` or "
                f"`{prefix}voice config reset <key>`."
            )
            await self._send(ctx, "\n".join(lines))
            return

        if sub == "get":
            if len(parts) < 2:
                await self._send(
                    ctx, f"Usage: `{prefix}voice config get <key>`"
                )
                return
            key = parts[1].strip()
            try:
                value, source = await asyncio.to_thread(
                    voice_ops.get_setting_with_source, key, db_path=self.db_path
                )
            except ValueError as exc:
                await self._send(ctx, _safe_text(str(exc), 300))
                return
            except Exception as exc:
                logger.warning("voice_admin.config_get_failed error=%s", type(exc).__name__)
                await self._send(ctx, "Could not read that voice setting right now.")
                return
            await self._send(
                ctx,
                f"`{key}` = `{_clip(value, 128) or '(empty)'}` ({source})",
            )
            return

        if sub == "set":
            if len(parts) < 3 or not parts[2].strip():
                await self._send(
                    ctx,
                    f"Usage: `{prefix}voice config set <key> <value>`\n"
                    f"Keys: {', '.join(voice_ops.SETTING_SPECS_BY_KEY)}",
                )
                return
            key = parts[1].strip()
            value = parts[2].strip()
            try:
                canonical = await asyncio.to_thread(
                    voice_ops.set_setting,
                    key,
                    value,
                    updated_by=getattr(getattr(ctx, "author", None), "id", None),
                    db_path=self.db_path,
                )
            except ValueError as exc:
                await self._send(ctx, _safe_text(str(exc), 300))
                return
            except Exception as exc:
                logger.warning("voice_admin.config_set_failed error=%s", type(exc).__name__)
                await self._send(ctx, "Could not save that voice setting right now.")
                return
            await self._send(
                ctx,
                f"Set `{_safe_text(key, 64)}` = `{_clip(canonical, 128) or '(empty)'}` "
                "(runtime override).",
            )
            return

        if sub == "reset":
            if len(parts) < 2:
                await self._send(
                    ctx, f"Usage: `{prefix}voice config reset <key>`"
                )
                return
            key = parts[1].strip()
            try:
                restored = await asyncio.to_thread(
                    voice_ops.reset_setting, key, db_path=self.db_path
                )
            except ValueError as exc:
                await self._send(ctx, _safe_text(str(exc), 300))
                return
            except Exception as exc:
                logger.warning("voice_admin.config_reset_failed error=%s", type(exc).__name__)
                await self._send(ctx, "Could not reset that voice setting right now.")
                return
            await self._send(
                ctx,
                f"Reset `{_safe_text(key, 64)}` to `{_clip(restored, 128) or '(empty)'}`.",
            )
            return

        await self._send(
            ctx,
            f"Usage: `{prefix}voice config [show|get <key>|set <key> <value>|reset <key>]`",
        )

    async def _cmd_metrics(self, ctx):
        error = self._admin_error(ctx, "metrics")
        if error:
            await self._send(ctx, error)
            return
        try:
            metrics = await asyncio.to_thread(voice_ops.get_metrics, db_path=self.db_path)
        except Exception as exc:
            logger.warning("voice_admin.metrics_failed error=%s", type(exc).__name__)
            await self._send(ctx, "Could not load voice metrics right now.")
            return
        if not metrics:
            await self._send(ctx, "No voice metrics recorded yet.")
            return
        lines = ["**Voice metrics**"]
        for name, count in metrics.items():
            lines.append(f"`{name}`: {count}")
        await self._send(ctx, "\n".join(lines))

    # ------------------------------------------------------------------
    # Per-user and transcripts
    # ------------------------------------------------------------------

    async def _cmd_optout(self, ctx, action: str):
        author = getattr(ctx, "author", None)
        user_id = _int_id(getattr(author, "id", None))
        if user_id <= 0:
            await self._send(ctx, "Could not identify your Discord user.")
            return
        raw = str(action or "").strip().lower()
        try:
            control = await asyncio.to_thread(
                voice_ops.get_user_control, user_id, db_path=self.db_path
            )
        except Exception as exc:
            logger.warning("voice_admin.optout_read_failed error=%s", type(exc).__name__)
            control = None
        current = bool(control and control.opted_out)

        if raw in ("", "status"):
            state = "opted out" if current else "active"
            await self._send(
                ctx,
                f"Your voice status: **{state}**.\n"
                f"Use `{_prefix(ctx)}voice optout on|off`.",
            )
            return

        if raw in ("toggle",):
            new_value = not current
        elif raw in ("on", "true", "1", "yes", "enable", "enabled"):
            new_value = True
        elif raw in ("off", "false", "0", "no", "disable", "disabled"):
            new_value = False
        else:
            await self._send(
                ctx, f"Usage: `{_prefix(ctx)}voice optout [on|off|status]`"
            )
            return

        try:
            await asyncio.to_thread(
                voice_ops.set_user_control,
                user_id,
                opted_out=new_value,
                muted=False if not new_value else None,
                updated_by=user_id,
                db_path=self.db_path,
            )
        except Exception as exc:
            logger.warning("voice_admin.optout_save_failed error=%s", type(exc).__name__)
            await self._send(ctx, "Could not update your voice opt-out right now.")
            return
        if new_value:
            await self._send(
                ctx,
                "You are opted out of voice capture, transcripts and relay. "
                f"Use `{_prefix(ctx)}voice optout off` or `{_prefix(ctx)}voice unmute` to return.",
            )
        else:
            await self._send(ctx, "Voice opt-out cleared; you are active again.")

    async def _cmd_transcripts(self, ctx, raw_page: str):
        prefix = _prefix(ctx)
        page_text = str(raw_page or "").strip()
        page = 1
        if page_text:
            if not page_text.isdigit() or int(page_text) <= 0:
                await self._send(ctx, f"Usage: `{prefix}voice transcripts [page]`")
                return
            page = int(page_text)

        admin = _is_admin(ctx)
        user_filter = None if admin else _int_id(getattr(getattr(ctx, "author", None), "id", None))
        if not admin and user_filter <= 0:
            await self._send(ctx, "Could not identify your Discord user.")
            return

        try:
            result = await asyncio.to_thread(
                voice_ops.get_transcripts_page,
                page,
                TRANSCRIPT_PAGE_SIZE,
                user_id=user_filter,
                db_path=self.transcripts_db_path,
            )
        except Exception as exc:
            logger.warning("voice_admin.transcripts_failed error=%s", type(exc).__name__)
            await self._send(ctx, "Could not load voice transcripts right now.")
            return

        if result.total == 0:
            if admin:
                await self._send(ctx, "No voice transcripts stored yet.")
            else:
                await self._send(ctx, "You have no voice transcripts.")
            return
        if page > result.total_pages:
            await self._send(
                ctx,
                f"Page {page} is out of range (1-{result.total_pages}).",
            )
            return

        scope_label = "all users" if admin else "your transcripts"
        lines = [
            f"**Voice transcripts — page {page}/{result.total_pages} "
            f"({result.total} total, {scope_label})**"
        ]
        for entry in result.entries:
            lines.append(voice_ops.format_transcript_entry(entry))
        await self._send(ctx, "\n".join(lines))

    # ------------------------------------------------------------------
    # Command entry point
    # ------------------------------------------------------------------

    @commands.hybrid_command(
        name="voice",
        aliases=["voiceops"],
        description="Voice operations controls, config, metrics and transcripts.",
    )
    @app_commands.describe(args="status, join, leave, skip, pause, resume, mute, relay, config, metrics, optout, transcripts")
    async def voice(self, ctx, *, args: str = ""):
        """Voice operations controls and transcripts.
        Usage: `voice status|join|leave|skip|pause|resume|mute|relay|config|metrics`,
        `voice optout on|off`, `voice transcripts [page]`.
        Examples: `!voice status`, `!voice skip`, `!voice optout on`,
        `!voice transcripts 2`."""
        await maybe_defer(ctx)
        prefix = _prefix(ctx)
        self.voice.help = _VOICE_HELP.format(prefix=prefix)
        raw = str(args or "").strip()
        if not raw or raw.lower() in ("help", "usage"):
            await self._send(ctx, _VOICE_HELP.format(prefix=prefix))
            return
        parts = raw.split(None, 1)
        original_sub = parts[0].lower()
        sub = original_sub
        rest = parts[1].strip() if len(parts) > 1 else ""
        aliases = {
            "state": "status",
            "transcript": "transcripts",
        }
        sub = aliases.get(sub, sub)
        if original_sub == "unmute":
            sub = "optout"
            rest = "off"

        if sub == "status":
            await self._cmd_status(ctx, sub)
        elif sub == "join":
            await self._cmd_join(ctx)
        elif sub == "leave":
            await self._cmd_leave(ctx)
        elif sub == "skip":
            await self._cmd_skip(ctx)
        elif sub == "pause":
            await self._cmd_pause(ctx, resume=False)
        elif sub == "resume":
            await self._cmd_pause(ctx, resume=True)
        elif sub == "mute":
            await self._cmd_toggle_setting(ctx, "muted", "global mute", rest)
        elif sub == "relay":
            await self._cmd_toggle_setting(ctx, "relay_enabled", "relay", rest)
        elif sub == "config":
            await self._cmd_config(ctx, rest)
        elif sub == "metrics":
            await self._cmd_metrics(ctx)
        elif sub == "optout":
            await self._cmd_optout(ctx, rest)
        elif sub == "transcripts":
            await self._cmd_transcripts(ctx, rest)
        else:
            await self._send(
                ctx,
                f"Unknown voice option `{_safe_text(sub, 32)}`.\n"
                + _VOICE_HELP.format(prefix=prefix),
            )

    @voice.autocomplete("args")
    async def voice_args_autocomplete(self, interaction, current):
        text = str(current or "").strip()
        lower = text.lower()
        if lower.startswith("config ") or lower == "config":
            try:
                keys = list(voice_ops.SETTING_SPECS_BY_KEY)
            except Exception:
                keys = []
            choices = [
                (f"config {action} {key}", f"config {action} {key}")
                for action in ("get", "set", "reset")
                for key in keys[:10]
            ]
            await respond_autocomplete(interaction, filter_choices(choices, text))
            return
        await respond_autocomplete(
            interaction,
            filter_choices([(item, item) for item in VOICE_SUBCOMMANDS], text),
        )


async def setup(bot):
    await bot.add_cog(VoiceAdminCog(bot))
    logger.info("VoiceAdminCog loaded.")
