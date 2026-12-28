"""Own the Discord connection and capture listener for one bot."""

import asyncio
import logging
import os
from threading import Lock
from time import monotonic

import discord

from bot import config as config_module
from bot import server_config, voice_ops
from bot.audio_capture import RingBufferAudioSink
from bot.config import (
    CAPTURE_PERSONA,
    CHAT_CHANNEL_ID,
    GUILD_ID,
    VOICE_CHANNEL_ID,
)
from bot.voice_jobs import SpeechRequest, VoiceRoom, voice_time_us
from bot.voice_receive import CaptureVoiceClient, failed_reader_parts, patch_voice_recv_opus_decoder
from bot.workers.stop_flags import record_stop

logger = logging.getLogger(__name__)


class RoomPlayback:
    """Serialize replies and tell the capture thread which bot is speaking."""

    def __init__(self):
        self.turn = asyncio.Lock()
        self._lock = Lock()
        self._speaker = None
        self._audible_until = 0.0

    def started(self, persona: str) -> None:
        with self._lock:
            self._speaker = persona
            self._audible_until = float("inf")

    def finished(self) -> None:
        with self._lock:
            self._audible_until = monotonic() + 0.5

    def audible_persona(self) -> str | None:
        with self._lock:
            return self._speaker if monotonic() < self._audible_until else None


class VoiceSession:
    def __init__(
        self,
        bot,
        *,
        guild_id=None,
        channel_id=None,
        capture_persona=CAPTURE_PERSONA,
        room_playback: RoomPlayback | None = None,
    ):
        self.bot = bot
        if guild_id is None:
            guild_id = (
                GUILD_ID
                if str(GUILD_ID) not in ("", "0")
                else config_module.GUILD_ID
            )
        try:
            self.guild_id = int(guild_id or 0)
        except (TypeError, ValueError):
            self.guild_id = 0
        if channel_id is None:
            default_voice = (
                VOICE_CHANNEL_ID
                if str(VOICE_CHANNEL_ID) not in ("", "0")
                else config_module.VOICE_CHANNEL_ID
            )
            channel_id = server_config.get_voice_channel_id(
                self.guild_id,
                fallback=default_voice,
            )
        self.channel_id = channel_id
        self.captures_audio = bot.persona == capture_persona
        self.room_playback = room_playback if room_playback is not None else RoomPlayback()
        self._lock = asyncio.Lock()
        self._closed = False
        self._capture_client = None
        self._sink = None
        self._active_playback: tuple[discord.VoiceClient, SpeechRequest] | None = None
        self._stopped_before_us = -1
        self._paused = False
        self._resumed = asyncio.Event()
        self._resumed.set()
        self._left = False

    @property
    def room(self) -> VoiceRoom:
        return VoiceRoom(self.guild_id, self.channel_id)

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def has_left(self) -> bool:
        return self._left

    @property
    def active_speech(self) -> SpeechRequest | None:
        if self._active_playback is None:
            return None
        return self._active_playback[1]

    def active_playback_age_s(self) -> float | None:
        speech = self.active_speech
        if speech is None or not speech.started_at_us:
            return None
        return max(0.0, (voice_time_us() - speech.started_at_us) / 1_000_000)

    def channel_for(self, room: VoiceRoom) -> discord.VoiceChannel | None:
        if self._closed or room != self.room:
            return None
        guild = self.bot.get_guild(room.guild_id)
        channel = guild.get_channel(room.channel_id) if guild is not None else None
        return channel if isinstance(channel, discord.VoiceChannel) else None

    def has_listeners(self, room: VoiceRoom) -> bool:
        # A reconnect can outlast response generation and synthesis. Only
        # playback requires a connected client in addition to human listeners.
        channel = self.channel_for(room)
        return channel is not None and any(not member.bot for member in channel.members)

    def can_relay_text(self, room: VoiceRoom, text_channel_id: int) -> bool:
        if not voice_ops.get_relay_enabled() or voice_ops.get_muted():
            return False
        effective_chat_channel = server_config.get_chat_channel_id(
            room.guild_id, fallback=CHAT_CHANNEL_ID
        )
        if text_channel_id != effective_chat_channel:
            return False
        voice = self.channel_for(room)
        if voice is None:
            return False
        source = voice.guild.get_channel(text_channel_id)
        if not isinstance(source, discord.TextChannel):
            return False
        listeners = [member for member in voice.members if not member.bot]
        return bool(listeners) and all(source.permissions_for(member).view_channel for member in listeners)

    def speech_cancelled(self, speech: SpeechRequest) -> bool:
        return speech.room == self.room and speech.started_at_us <= self._stopped_before_us

    def start_playback(self, client, source, speech: SpeechRequest, *, after) -> bool:
        # The Redis lookup can race a stop handled by this bot before play().
        if (
            self._closed
            or self._paused
            or voice_ops.get_muted()
            or speech.is_expired()
            or self.speech_cancelled(speech)
        ):
            return False
        if speech.text_channel_id is not None and not self.can_relay_text(speech.room, speech.text_channel_id):
            return False
        self.room_playback.started(speech.persona)
        try:
            client.play(source, after=after)
        except Exception:
            self.room_playback.finished()
            raise
        self._active_playback = (client, speech)
        return True

    def finish_playback(self, speech: SpeechRequest) -> None:
        if self._active_playback is not None and self._active_playback[1] is speech:
            self._active_playback = None
            self.room_playback.finished()

    def stop_playback(self, speech: SpeechRequest) -> None:
        if self._active_playback is not None and self._active_playback[1] is speech:
            self._stop_playing(self._active_playback[0])

    def stop_active_playback(self) -> bool:
        """Stop whatever is currently playing without changing stop cutoffs."""
        if self._active_playback is None:
            return False
        client, _speech = self._active_playback
        try:
            self._stop_playing(client)
            return True
        except Exception as exc:
            logger.warning(
                "voice_session.stop_active_failed error=%s", type(exc).__name__
            )
            return False

    def pause(self) -> bool:
        """Pause playback and hold queued speech until resumed."""
        self._paused = True
        self._resumed.clear()
        if self._active_playback is not None:
            client, _speech = self._active_playback
            pause = getattr(client, "pause", None)
            if callable(pause):
                try:
                    pause()
                except Exception as exc:
                    logger.warning(
                        "voice_session.pause_client_failed error=%s",
                        type(exc).__name__,
                    )
        return True

    def resume(self) -> bool:
        """Resume queued and paused playback."""
        self._paused = False
        self._resumed.set()
        if self._active_playback is not None:
            client, _speech = self._active_playback
            resume = getattr(client, "resume", None)
            is_paused = getattr(client, "is_paused", None)
            try:
                paused = is_paused() if callable(is_paused) else True
            except Exception:
                paused = True
            if callable(resume) and paused:
                try:
                    resume()
                except Exception as exc:
                    logger.warning(
                        "voice_session.resume_client_failed error=%s",
                        type(exc).__name__,
                    )
        return True

    async def wait_until_resumed(self) -> None:
        """Block new playback while admin pause is active."""
        await self._resumed.wait()

    def stop_speech(self, room: VoiceRoom, stopped_at_us: int) -> bool:
        if room != self.room:
            return False
        self._stopped_before_us = max(self._stopped_before_us, stopped_at_us)
        if self._active_playback is None:
            return False
        client, speech = self._active_playback
        channel = self.channel_for(room)
        if (
            self.speech_cancelled(speech)
            and channel is not None
            and channel.guild.voice_client is client
            and client.is_connected()
            and getattr(client.channel, "id", None) == room.channel_id
            and client.is_playing()
        ):
            self._stop_playing(client)
            return True
        return False

    async def skip(self, *, target: str = "all", stopped_at_us: int | None = None) -> bool:
        """Stop current playback and cancel older queued speech for this room."""
        cutoff = stopped_at_us if type(stopped_at_us) is int and stopped_at_us > 0 else voice_time_us()
        stopped = self.stop_speech(self.room, cutoff)
        if not stopped and self._active_playback is not None:
            client, speech = self._active_playback
            if speech.room == self.room and speech.started_at_us <= cutoff:
                try:
                    self._stop_playing(client)
                    stopped = True
                except Exception as exc:
                    logger.warning(
                        "voice_session.skip_stop_failed error=%s", type(exc).__name__
                    )
        try:
            await record_stop(self.room, target, cutoff)
        except Exception as exc:
            logger.warning(
                "voice_session.skip_record_failed error=%s", type(exc).__name__
            )
        return stopped

    async def join(self) -> discord.VoiceClient | None:
        """Connect to the configured room even after an explicit leave."""
        if self._closed:
            return None
        self._left = False
        return await self.reconcile(force=True)

    async def leave(self) -> bool:
        """Detach capture, stop playback and disconnect from the configured guild."""
        async with self._lock:
            self._left = True
            self._paused = False
            self._resumed.set()
            self._detach_capture()
            guild = self.bot.get_guild(self.guild_id)
            client = getattr(guild, "voice_client", None) if guild is not None else None
            if self._active_playback is not None:
                active_client, _speech = self._active_playback
                try:
                    self._stop_playing(active_client)
                except Exception as exc:
                    logger.warning(
                        "voice_session.leave_stop_failed error=%s", type(exc).__name__
                    )
                self._active_playback = None
                self.room_playback.finished()
            if client is None:
                return False
            try:
                await client.disconnect(force=True)
                return True
            except Exception as exc:
                logger.warning(
                    "voice_session.leave_failed error=%s", type(exc).__name__
                )
                return False

    def _stop_playing(self, client: discord.VoiceClient) -> None:
        if self.captures_audio:
            client.stop_playing()
        else:
            client.stop()

    def _detach_capture(self) -> None:
        sink, self._sink = self._sink, None
        client, self._capture_client = self._capture_client, None
        if sink is not None:
            sink.cleanup()
            if client.sink is sink:
                client.stop_listening()

    def _ensure_capture(self, client, channel) -> None:
        if self._sink is not None and client.sink is self._sink and client.is_listening():
            return
        self._detach_capture()
        if client.sink is not None:
            client.stop_listening()

        patch_voice_recv_opus_decoder()
        # 4 MiB holds a full 10-second stereo PCM chunk with room to spare.
        sink = RingBufferAudioSink(
            client,
            channel,
            buffer_size=4 * 1024 * 1024,
            output_dir=os.getenv("USER_AUDIO_DIR", "user_audio"),
            audible_persona=self.room_playback.audible_persona,
        )
        try:
            client.listen(sink)
        except Exception:
            sink.cleanup()
            raise
        self._capture_client = client
        self._sink = sink
        logger.info("%s listening in voice channel %s", self.bot.name, channel.id)

    async def reconcile(
        self, *, occupied_only=False, wait_for_disconnect=False, force=False
    ) -> discord.VoiceClient | None:
        """Bring the connection and listener back to the configured room."""
        async with self._lock:
            if self._closed or (self._left and not force):
                return None
            guild = self.bot.get_guild(self.guild_id)
            channel = guild.get_channel(self.channel_id) if guild is not None else None
            if not isinstance(channel, discord.VoiceChannel):
                if not occupied_only:
                    logger.error(
                        "%s cannot find configured voice guild=%s channel=%s",
                        self.bot.name,
                        self.guild_id,
                        self.channel_id,
                    )
                return None
            if occupied_only and not any(not member.bot for member in channel.members):
                return None

            try:
                client = guild.voice_client
                if wait_for_disconnect and client is not None:
                    # Discord also handles a gateway kick and removes its client
                    # from the cache. Wait for that cleanup before replacing it.
                    self._detach_capture()
                    try:
                        async with asyncio.timeout(2):
                            while guild.voice_client is client:
                                await asyncio.sleep(0.05)
                    except TimeoutError:
                        return None
                    if self._closed:
                        return None
                    client = guild.voice_client

                client = await self._connect(client, channel)
                if (
                    client is None
                    or self._closed
                    or guild.voice_client is not client
                    or not client.is_connected()
                    or getattr(client.channel, "id", None) != channel.id
                ):
                    return None
                if self.captures_audio:
                    self._ensure_capture(client, channel)
                return client
            except Exception:
                logger.exception("%s voice recovery failed channel=%s", self.bot.name, channel.id)
                return None

    async def _connect(self, client, channel) -> discord.VoiceClient | None:
        client_class = CaptureVoiceClient if self.captures_audio else discord.VoiceClient
        if client is not None:
            if isinstance(client, client_class) and client.is_connected():
                failed = failed_reader_parts(client) if self.captures_audio else []
                if failed:
                    logger.warning("%s voice reader failed parts=%s", self.bot.name, failed)
                elif getattr(client.channel, "id", None) == channel.id:
                    return client
                else:
                    self._detach_capture()
                    self._stop_playing(client)
                    try:
                        await client.move_to(channel)
                    except (discord.InvalidData, TimeoutError):
                        logger.warning("%s voice move failed channel=%s", self.bot.name, channel.id)
                    if client.is_connected() and getattr(client.channel, "id", None) == channel.id:
                        return client

            self._detach_capture()
            await client.disconnect(force=True)
        else:
            self._detach_capture()

        if self._closed:
            return None
        return await channel.connect(cls=client_class)

    async def on_voice_state_update(self, member, before, after) -> None:
        before_id = getattr(before.channel, "id", None)
        after_id = getattr(after.channel, "id", None)
        if self._closed or member.guild.id != self.guild_id or before_id == after_id:
            return

        if member.id == getattr(self.bot.user, "id", None):
            # Our own disconnect and move requests emit these events too.
            # The ongoing reconciliation checks the resulting connection.
            if not self._lock.locked():
                await self.reconcile(wait_for_disconnect=after_id is None)
        elif not member.bot:
            if before_id == self.channel_id and self._sink is not None:
                self._sink.forget_user(member.id)
            if after_id == self.channel_id:
                if self._active_playback is not None:
                    client, speech = self._active_playback
                    if speech.text_channel_id is not None and not self.can_relay_text(speech.room, speech.text_channel_id):
                        self._stop_playing(client)
                await self.reconcile()

    async def close(self) -> None:
        self._closed = True
        self._paused = False
        self._resumed.set()
        async with self._lock:
            self._detach_capture()
            guild = self.bot.get_guild(self.guild_id)
            client = guild.voice_client if guild is not None else None
            if client is not None:
                await client.disconnect(force=True)


async def voice_watchdog(bot, *, check_interval_seconds=10.0) -> None:
    while True:
        await asyncio.sleep(check_interval_seconds)
        await bot.voice_session.reconcile(occupied_only=True)
