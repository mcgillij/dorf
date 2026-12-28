import logging
import time
from random import choice

import asyncio
import discord
from discord import app_commands
from discord.ext import commands

from bot.processing import (
    queue_derf_message_processing,
    queue_nic_message_processing,
    process_derf_response,
    process_nic_response,
)
from bot.utilities import filter_message, LLMClient
from bot.voice_jobs import voice_time_us
from bot.voice_session import RoomPlayback, VoiceSession, voice_watchdog

from bot.workers.process_response_worker import (
    pet_tts_task,
    process_android_response_queue,
    process_desktop_response_queue,
    process_pet_check_queue,
    process_derf_response_queue,
    process_nic_response_queue,
)
from bot.workers.process_summarizer_worker import (
    process_derf_summarizer_queue,
    process_nic_summarizer_queue,
)
from bot.workers.audio_worker import derf_audio_task, nic_audio_task
from bot.workers.playback_worker import playback_derf_task, playback_nic_task
from bot.workers.voice_queue_processor import (
    monitor_derf_response_queue,
    monitor_nic_response_queue,
)
from bot.workers.voice_control_worker import monitor_voice_control_queue

from bot.constants import (
    DISCORD_HEARTBEAT_KEY_PREFIX,
    FILTERED_RESPONSES,
    WORKER_READY_TTL_S,
)
from bot.config import AvatarState
from bot.redis_client import async_redis_client
from bot.slash import sync_guild_id
from bot.statemanager import avatar_activity

logger = logging.getLogger(__name__)


async def discord_heartbeat_task(bot):
    """Publish a short-lived gateway heartbeat for deep health/status."""
    key = f"{DISCORD_HEARTBEAT_KEY_PREFIX}:{bot.name}"
    interval = max(1.0, WORKER_READY_TTL_S / 3)
    try:
        while True:
            try:
                await async_redis_client.set(
                    key, str(time.time()), ex=WORKER_READY_TTL_S
                )
            except Exception:
                logger.warning("discord.heartbeat_failed bot=%s", bot.name)
            await asyncio.sleep(interval)
    finally:
        try:
            async with asyncio.timeout(1):
                await async_redis_client.delete(key)
        except Exception:
            pass


# Configure bot and intents
INTENTS = discord.Intents.default()
INTENTS.message_content = True
INTENTS.voice_states = True
INTENTS.emojis = True
INTENTS.emojis_and_stickers = True
INTENTS.guilds = True
INTENTS.guild_messages = True
INTENTS.guild_reactions = True
INTENTS.guild_scheduled_events = True
INTENTS.guild_polls = True
INTENTS.members = True
INTENTS.messages = True
INTENTS.moderation = True
INTENTS.polls = True
INTENTS.presences = True
INTENTS.reactions = True
INTENTS.typing = True
INTENTS.dm_messages = True

EXTENTIONS = [
    "bot.leveling",
    "bot.adventure",
    "bot.quotes",
    "bot.emoji",
    "bot.poll",
    "bot.misc",
    "bot.db_cog",
    "bot.search",
    "bot.services",
    "bot.macro",
    "bot.faction",
    "bot.combo",
    "bot.metrics",
    "bot.sdcog",
    "bot.news",
    "bot.translate",
    "bot.statemanager",
    "bot.memory_cog",
    "bot.preferences_cog",
    "bot.reminder_cog",
    "bot.notes_cog",
    "bot.moderation",
    "bot.voice_admin_cog",
    "bot.server_config_cog",
    "bot.data_admin_cog",
]

NIC_EXTENTIONS = [
    "bot.insulter",
    "bot.memory_cog",
    "bot.misc",
    "bot.db_cog",
    "bot.preferences_cog",
    "bot.reminder_cog",
    "bot.notes_cog",
    "bot.voice_admin_cog",
    "bot.server_config_cog",
    "bot.data_admin_cog",
]


class BaseBot(commands.Bot):
    def __init__(self, name, prefix, persona, *args, room_playback: RoomPlayback | None = None, **kwargs):
        super().__init__(command_prefix=prefix, intents=INTENTS, *args, **kwargs)
        self.name = name
        self.persona = persona
        self.voice_session = VoiceSession(self, room_playback=room_playback)
        # Optional cog; some workers (e.g., playback) check this attribute.
        self.statemanager = None
        # on_ready can fire again after a full reconnect; workers must only
        # ever be spawned once or competing consumers corrupt the queues.
        self._workers_started = False
        self._worker_tasks = []
        self._shutdown_task: asyncio.Task[None] | None = None
        self._app_sync_task: asyncio.Task[None] | None = None
        self._app_sync_started = False
        self._app_sync_done = False
        self._app_sync_error: BaseException | None = None
        self._app_sync_result = None
        self.tree.on_error = self.on_app_command_error

    def spawn_workers(self, factories):
        """Start each (name, coroutine_fn) worker once per bot process.

        Workers are supervised: if one dies (an exception outside its internal
        loop guard, or a crash that kills the task), it is restarted with
        exponential backoff so a single failure can't silently kill the voice
        pipeline.

        The once-guard lives in the caller: only call this from a
        `_workers_started`-guarded section whose flag was claimed
        synchronously (before any await), so a second on_ready task can never
        reach it.
        """
        if self._shutdown_task is not None:
            return
        for worker_name, factory in factories:
            task = self.spawn_supervised(worker_name, factory)
            self._worker_tasks.append(task)
        task = self.spawn_supervised("discord_heartbeat", discord_heartbeat_task)
        self._worker_tasks.append(task)
        task = self.spawn_supervised("voice_watchdog", voice_watchdog)
        self._worker_tasks.append(task)

    async def shutdown(self) -> None:
        await self.close()

    async def close(self) -> None:
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(self._close(), name=f"{self.name}:close")
        # The gateway can call close() from start(). Cancelling start() should
        # leave that cleanup running for the process supervisor to await.
        await asyncio.shield(self._shutdown_task)

    async def _close(self) -> None:
        tasks, self._worker_tasks = list(self._worker_tasks), []
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        sync_task = getattr(self, "_app_sync_task", None)
        if sync_task is not None and not sync_task.done():
            sync_task.cancel()
            await asyncio.gather(sync_task, return_exceptions=True)
        try:
            await self.voice_session.close()
        finally:
            await super().close()

    def spawn_supervised(self, worker_name, factory):
        """Run `factory(self)` forever, restarting it with backoff if it dies."""
        async def _runner():
            delay = 1.0
            while True:
                started = time.monotonic()
                try:
                    await factory(self)
                    # Workers are while-True loops; a normal return means the
                    # loop broke unexpectedly.
                    logger.warning(
                        "%s worker %s exited unexpectedly; restarting.",
                        self.name,
                        worker_name,
                    )
                except asyncio.CancelledError:
                    logger.info(
                        "%s worker %s cancelled; not restarting.",
                        self.name,
                        worker_name,
                    )
                    raise
                except Exception:
                    logger.exception(
                        "%s worker %s crashed; restarting in %.1fs.",
                        self.name,
                        worker_name,
                        delay,
                    )
                # A worker that ran healthy for a while resets the backoff; one
                # that crash-loops backs off up to a minute. Sleep with the
                # current delay first so the first restart is quick.
                ran = time.monotonic() - started
                await asyncio.sleep(delay)
                if ran > 60.0:
                    delay = 1.0
                else:
                    delay = min(delay * 2, 60.0)

        task = asyncio.create_task(_runner(), name=f"{self.name}:{worker_name}")
        return task

    async def on_ready(self):
        logger.info(f"{self.name} is ready.")

    def schedule_app_command_sync(self):
        """Schedule a single background application-command tree sync.

        Commands are synced once per process after extensions are loaded, so
        gateway reconnects do not issue duplicate syncs and startup is never
        blocked by Discord's command-registration API. Set SLASH_SYNC_GUILD_ID
        for guild-scoped sync while developing.
        """
        if getattr(self, "_app_sync_started", False):
            return getattr(self, "_app_sync_task", None)
        tree = getattr(self, "tree", None)
        if tree is None or not callable(getattr(tree, "sync", None)):
            return None
        self._app_sync_started = True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No running loop (e.g. direct method use in tests); sync can be
            # run explicitly through _sync_app_commands instead.
            self._app_sync_started = False
            return None
        self._app_sync_task = loop.create_task(
            self._sync_app_commands(), name=f"{self.name}:slash_sync"
        )
        return self._app_sync_task

    async def _sync_app_commands(self, *, guild_id: int | None = None):
        """Sync hybrid/app commands once; log failures without crashing."""
        if getattr(self, "_app_sync_done", False):
            return getattr(self, "_app_sync_result", None)
        if getattr(self, "_app_sync_error", None) is not None:
            return None
        target_guild_id = sync_guild_id() if guild_id is None else guild_id
        tree = getattr(self, "tree", None)
        if tree is None or not callable(getattr(tree, "sync", None)):
            return None
        scope = f"guild:{target_guild_id}" if target_guild_id else "global"
        try:
            if target_guild_id:
                synced = await tree.sync(guild=discord.Object(id=target_guild_id))
            else:
                synced = await tree.sync()
        except Exception as error:
            self._app_sync_error = error
            self._app_sync_done = True
            logger.error(
                "slash.command_sync_failed bot=%s scope=%s error=%s; "
                "prefix commands remain available",
                getattr(self, "name", "bot"),
                scope,
                type(error).__name__,
                exc_info=error,
            )
            return None
        self._app_sync_done = True
        self._app_sync_result = synced
        logger.info(
            "slash.commands_synced bot=%s scope=%s count=%s",
            getattr(self, "name", "bot"),
            scope,
            len(synced or ()),
        )
        return synced

    async def _send_interaction_error(self, interaction, content: str) -> None:
        try:
            response = getattr(interaction, "response", None)
            is_done = getattr(response, "is_done", None)
            if response is not None and (not callable(is_done) or not is_done()):
                await response.send_message(content, ephemeral=True)
                return
            followup = getattr(interaction, "followup", None)
            if followup is not None:
                await followup.send(content, ephemeral=True)
        except discord.HTTPException:
            pass
        except Exception:
            logger.debug("slash.error_response_failed", exc_info=True)

    async def on_app_command_error(self, interaction, error):
        """Report application-command failures once with the prefix wording."""
        if isinstance(error, app_commands.CommandOnCooldown):
            message = f"Slow down — try again in {error.retry_after:.0f}s"
        elif isinstance(error, app_commands.CheckFailure):
            message = "You don't have permission to use that here."
        elif isinstance(error, app_commands.TransformerError):
            message = f"Bad arguments: {error}"
        elif isinstance(error, app_commands.CommandInvokeError):
            original = getattr(error, "original", error)
            logger.error(
                "app command %s failed: %s",
                getattr(getattr(interaction, "command", None), "name", "unknown"),
                original,
                exc_info=original,
            )
            message = (
                "Something went wrong running that command — it's been logged."
            )
        else:
            logger.error(
                "app command %s failed: %s",
                getattr(getattr(interaction, "command", None), "name", "unknown"),
                error,
                exc_info=error,
            )
            message = (
                "Something went wrong running that command — it's been logged."
            )
        await self._send_interaction_error(interaction, message)

    async def on_command_error(self, ctx, error):
        """Report command failures once for both bots."""
        if isinstance(error, commands.CommandNotFound):
            return  # prefix typos are noise, not errors
        if isinstance(error, commands.CommandOnCooldown):
            await ctx.send(f"Slow down — try again in {error.retry_after:.0f}s")
            return
        if isinstance(error, commands.NoPrivateMessage):
            await ctx.send("That command only works in a server.")
            return
        if isinstance(error, commands.CheckFailure):
            await ctx.send("You don't have permission to use that here.")
            return
        if isinstance(error, commands.UserInputError):
            await ctx.send(f"Bad arguments: {error}")
            return
        if isinstance(error, commands.CommandInvokeError):
            error = error.original
        logger.error(
            "command %s failed: %s", ctx.command, error, exc_info=error
        )
        try:
            await ctx.send(
                "Something went wrong running that command — it's been logged."
            )
        except discord.HTTPException:
            pass  # channel gone / DMs closed; the log line above is the record

    async def on_voice_state_update(self, member, before, after):
        await self.voice_session.on_voice_state_update(member, before, after)


@commands.command()
@commands.cooldown(3, 30.0, commands.BucketType.user)
async def derf(ctx, *, message: str):
    started_at_us = voice_time_us()
    logger.info("in derf")
    if filter_message(message):
        await ctx.send(choice(FILTERED_RESPONSES))
        return
    async with avatar_activity(ctx.bot, AvatarState.THINKING):
        uid = await queue_derf_message_processing(ctx, message)
        if uid is None:
            await ctx.send("The reply queue is full. Try again in a moment.")
            return
        await process_derf_response(ctx, uid, started_at_us)


@commands.command()
@commands.cooldown(3, 30.0, commands.BucketType.user)
async def nic(ctx, *, message: str):
    started_at_us = voice_time_us()
    uid = await queue_nic_message_processing(ctx, message)
    if uid is None:
        await ctx.send("The reply queue is full. Try again in a moment.")
        return
    await process_nic_response(ctx, uid, started_at_us)


class NicBot(BaseBot):
    def __init__(self, *args, **kwargs):
        super().__init__(name="nic_bot", prefix="#", persona="nic", *args, **kwargs)
        self.add_command(nic)
        self.llm = LLMClient("nic")

    async def on_ready(self):
        await super().on_ready()

        if not self._workers_started:
            # Claim the guard synchronously (before any await) so a second
            # on_ready task can never re-enter this block on a reconnect.
            self._workers_started = True
            self.spawn_workers(
                [
                    ("nic_audio", nic_audio_task),
                    ("nic_playback", playback_nic_task),
                    ("nic_response_worker", process_nic_response_queue),
                    ("nic_summarizer", process_nic_summarizer_queue),
                    ("nic_response_monitor", monitor_nic_response_queue),
                    ("nic_voice_control", monitor_voice_control_queue),
                ]
            )

        await self.voice_session.reconcile()

        for extension in NIC_EXTENTIONS:
            if extension not in self.extensions:
                try:
                    await self.load_extension(extension)
                except Exception:
                    logger.exception(
                        f"Failed to load extension {extension}; continuing without it."
                    )

        self.schedule_app_command_sync()
        logger.info(f"{self.name} setup complete")


class DerfBot(BaseBot):
    def __init__(self, *args, **kwargs):
        super().__init__(name="derfbot", prefix="!", persona="derf", *args, **kwargs)
        logger.info("attaching derf command")
        self.add_command(derf)
        self.llm = LLMClient("derf")

    async def on_ready(self):
        await super().on_ready()

        if not self._workers_started:
            # Claim the guard synchronously (before any await): discord.py
            # dispatches a new on_ready task per gateway READY, so a second
            # task landing while load_extension below awaits must not
            # re-enter this block and double-load extensions or spawn a
            # competing watchdog.
            self._workers_started = True
            for extension in EXTENTIONS:
                if extension not in self.extensions:
                    try:
                        await self.load_extension(extension)
                    except Exception:
                        logger.exception(
                            f"Failed to load extension {extension}; continuing without it."
                        )

            self.statemanager = self.get_cog("StateManager")
            if not self.statemanager:
                logger.warning("StateManager cog not found!")
            else:
                logger.info("StateManager successfully loaded.")

            self.spawn_workers(
                [
                    ("derf_audio", derf_audio_task),
                    ("derf_playback", playback_derf_task),
                    ("derf_response_worker", process_derf_response_queue),
                    ("pet_android_worker", process_android_response_queue),
                    ("pet_desktop_worker", process_desktop_response_queue),
                    ("pet_tts_worker", pet_tts_task),
                    ("pet_checks", process_pet_check_queue),
                    ("derf_summarizer", process_derf_summarizer_queue),
                    ("derf_response_monitor", monitor_derf_response_queue),
                    ("derf_voice_control", monitor_voice_control_queue),
                ]
            )

        await self.voice_session.reconcile()
        self.schedule_app_command_sync()
        logger.info(f"{self.name} setup complete")
