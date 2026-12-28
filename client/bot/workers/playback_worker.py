import asyncio
import os
import time
import discord
import logging
from dataclasses import dataclass, field
from bot import voice_ops
from bot.config import AvatarState
from bot.log_context import raw_request_id, request_id_context
from bot.statemanager import avatar_activity
from bot.constants import DERF_PLAYBACK_QUEUE, NIC_PLAYBACK_QUEUE
from bot.redis_client import async_redis_client
from bot.voice_jobs import PlaybackJob, voice_time_us
from bot.workers.speech_queue import SpeechQueue
from bot.workers.stop_flags import stop_requested

logger = logging.getLogger(__name__)
_RECONNECT_TIMEOUT_S = 15.0
_ORDER_GAP_TIMEOUT_S = float(os.getenv("PLAYBACK_ORDER_GAP_TIMEOUT_S", "2.0"))
_ORDER_DEFER_SLEEP_S = 0.05
_ORDER_STATE_MAX = 256
_ORDER_STATE_IDLE_S = 300.0


@dataclass
class _PlaybackOrderState:
    expected: int = 1
    gap_since: float | None = None
    last_seen: float = 0.0
    ahead: set[int] = field(default_factory=set)


class PlaybackOrderer:
    """Enforce ascending chunk playback per (trace_id, unique_id).

    Out-of-order chunks are rotated back onto the queue until the missing
    earlier chunk arrives. If a gap persists for ``gap_timeout_s`` (for
    example because a chunk failed synthesis and was dead-lettered), the
    missing line numbers are skipped and later chunks continue in order.
    Duplicate/stale chunks are dropped without replaying audio.
    """

    def __init__(self, *, gap_timeout_s: float | None = None, clock=time.monotonic):
        self.gap_timeout_s = (
            _ORDER_GAP_TIMEOUT_S if gap_timeout_s is None else float(gap_timeout_s)
        )
        self._clock = clock
        self._states: dict[tuple[str, str], _PlaybackOrderState] = {}

    @staticmethod
    def _key(job: PlaybackJob) -> tuple[str, str]:
        return (job.speech.trace_id, job.unique_id)

    def _prune(self, now: float) -> None:
        if len(self._states) < _ORDER_STATE_MAX:
            return
        stale = [
            key
            for key, state in self._states.items()
            if now - state.last_seen > _ORDER_STATE_IDLE_S
        ]
        for key in stale:
            self._states.pop(key, None)
        if len(self._states) >= _ORDER_STATE_MAX:
            oldest = min(self._states, key=lambda key: self._states[key].last_seen)
            self._states.pop(oldest, None)

    def _state(self, key: tuple[str, str], now: float) -> _PlaybackOrderState:
        state = self._states.get(key)
        if state is None:
            state = _PlaybackOrderState(last_seen=now)
            self._states[key] = state
        state.last_seen = now
        return state

    def classify(self, job: PlaybackJob) -> str:
        now = self._clock()
        self._prune(now)
        state = self._state(self._key(job), now)
        line = job.line_number
        if line < state.expected:
            return "duplicate"
        if line == state.expected:
            state.gap_since = None
            return "play"
        state.ahead.add(line)
        if state.gap_since is None:
            state.gap_since = now
            logger.info(
                "playback_worker.chunk_wait trace_id=%s unique_id=%s expected_line=%s received_line=%s",
                job.speech.trace_id,
                job.unique_id,
                state.expected,
                line,
            )
        if now - state.gap_since >= self.gap_timeout_s:
            # After a bounded wait, skip the permanently missing lines but
            # still play observed later chunks from the lowest line up.
            if line > min(state.ahead):
                return "defer"
            logger.warning(
                "playback_worker.chunk_gap_skipped trace_id=%s unique_id=%s missing_lines=%s-%s received_line=%s",
                job.speech.trace_id,
                job.unique_id,
                state.expected,
                line - 1,
                line,
            )
            state.ahead.discard(line)
            state.expected = line
            state.gap_since = None
            return "play"
        return "defer"

    def complete(self, job: PlaybackJob) -> None:
        now = self._clock()
        state = self._state(self._key(job), now)
        if job.line_number >= state.expected:
            state.expected = job.line_number + 1
            state.ahead = {
                line for line in state.ahead if line >= state.expected
            }
        state.gap_since = None
        state.last_seen = now


class PlaybackError(RuntimeError):
    pass


class VoiceOpusAudio(discord.FFmpegOpusAudio):
    def read(self) -> bytes:
        # FFmpeg writes an Ogg stream. Its metadata packets are not voice frames.
        packet = super().read()
        while packet.startswith((b"OpusHead", b"OpusTags")):
            packet = super().read()
        return packet


def _can_play_in_channel(voice_client, channel, unique_id) -> bool:
    if (
        voice_client is None
        or channel.guild.voice_client is not voice_client
        or not voice_client.is_connected()
    ):
        logger.info("playback_worker.voice_disconnected unique_id=%s", unique_id)
        return False

    connected_channel_id = getattr(voice_client.channel, "id", None)
    if connected_channel_id != channel.id:
        logger.info(
            "playback_worker.wrong_channel unique_id=%s expected_channel_id=%s connected_channel_id=%s",
            unique_id,
            channel.id,
            connected_channel_id,
        )
        return False

    if not any(not member.bot for member in channel.members):
        logger.info(
            "playback_worker.no_listeners unique_id=%s channel_id=%s",
            unique_id,
            channel.id,
        )
        return False

    return True


def _record_metric(metric: str) -> None:
    voice_ops.increment_metric(metric)


async def _record_playback_event(
    name,
    *,
    outcome,
    started=None,
    guild_id=None,
    channel_id=None,
    error_type=None,
):
    try:
        from bot import metrics as metrics_store

        await metrics_store.record_event_async(
            "voice",
            name,
            outcome=outcome,
            duration_ms=(
                (time.monotonic() - started) * 1000 if started is not None else None
            ),
            guild_id=guild_id,
            channel_id=channel_id,
            source="voice",
            error_type=error_type,
        )
    except Exception:
        logger.debug("playback_worker.metric_failed name=%s", name)


async def _play_item(bot_instance, job: PlaybackJob) -> bool:
    """Play a queued item in its recorded voice room."""
    session = bot_instance.voice_session
    async with session.room_playback.turn:
        wait_resumed = getattr(session, "wait_until_resumed", None)
        if callable(wait_resumed):
            await wait_resumed()
        return await _play_in_room(bot_instance, job)


async def _play_in_room(bot_instance, job: PlaybackJob) -> bool:
    unique_id, speech = job.unique_id, job.speech
    session = bot_instance.voice_session
    is_paused = getattr(session, "is_paused", False)
    if callable(is_paused):
        is_paused = is_paused()
    if is_paused:
        wait_resumed = getattr(session, "wait_until_resumed", None)
        if callable(wait_resumed):
            await wait_resumed()
    if speech.is_expired():
        logger.info("playback_worker.speech_expired trace_id=%s", speech.trace_id)
        return False
    if await asyncio.to_thread(voice_ops.get_muted):
        logger.info("playback_worker.muted trace_id=%s", speech.trace_id)
        return False
    channel = session.channel_for(speech.room)
    if channel is None or speech.persona != bot_instance.persona:
        logger.info("playback_worker.wrong_destination trace_id=%s", speech.trace_id)
        return False

    # Get the voice client for the guild
    guild = channel.guild
    voice_client = guild.voice_client

    if not voice_client or not voice_client.is_connected():
        if not session.has_listeners(speech.room) or session.speech_cancelled(speech):
            return False
        budget = _RECONNECT_TIMEOUT_S
        if speech.expires_at_us is not None:
            budget = min(budget, (speech.expires_at_us - voice_time_us()) / 1_000_000)
            if budget <= 0:
                return False
        logger.info("Voice client not connected. Attempting to reconnect...")
        try:
            async with asyncio.timeout(budget):
                await session.reconcile(occupied_only=True)
            if speech.is_expired() or session.channel_for(speech.room) is not channel:
                return False
            voice_client = guild.voice_client
        except TimeoutError as error:
            raise PlaybackError("voice_connect_timeout") from error
        except discord.ClientException as error:
            raise PlaybackError("voice_connect_failed") from error

    if not _can_play_in_channel(voice_client, channel, unique_id):
        return False

    # If someone just said stop/shutup, skip playback.
    if session.speech_cancelled(speech) or await stop_requested(speech):
        logger.info(
            "playback_worker.skipped_due_to_stop unique_id=%s trace_id=%s",
            unique_id,
            speech.trace_id,
        )
        _record_metric("playback_stopped")
        return False

    async with avatar_activity(bot_instance, AvatarState.TALKING):
        return await _play_connected(session, voice_client, channel, job)


async def _play_connected(session, voice_client, channel, job: PlaybackJob) -> bool:
    unique_id, opus_path, speech = job.unique_id, job.opus_path, job.speech
    audio_source = None
    played = False
    try:
        # Play the generated audio. If a leftover player is still active
        # (play() would raise 'Already playing audio' and we'd drop this
        # item), give it a bounded grace period to finish first, then
        # drop the item explicitly instead of letting play() throw.
        grace_started = time.monotonic()
        while voice_client.is_playing() and time.monotonic() - grace_started < 30.0:
            await asyncio.sleep(0.1)
        if voice_client.is_playing():
            logger.error(
                "playback_worker.leftover_player_still_playing unique_id=%s (dropping item)",
                unique_id,
            )
            raise PlaybackError("player_busy")

        # from_probe is an async classmethod; it must be awaited, not run
        # via to_thread (which would return an un-awaited coroutine).
        audio_source = await VoiceOpusAudio.from_probe(
            opus_path, method="fallback", options="-vn -b:a 128k"
        )

        # Final stop re-check: a stop issued during the grace/probe window
        # must still suppress this item before it starts.
        if await stop_requested(speech):
            logger.info("playback_worker.skipped_due_to_stop_late unique_id=%s", unique_id)
            _record_metric("playback_stopped")
            return False

        # Event-driven completion: the after= callback runs on the audio
        # player thread, so it must wake the loop thread-safely
        # (call_soon alone does not wake the selector).
        loop = asyncio.get_running_loop()
        done = asyncio.Event()
        playback_error = None

        def _after(error):
            nonlocal playback_error
            playback_error = error
            loop.call_soon_threadsafe(done.set)

        # Recheck after all awaits so a move during preparation cannot reroute playback.
        if not _can_play_in_channel(voice_client, channel, unique_id):
            return False
        played = session.start_playback(voice_client, audio_source, speech, after=_after)
        if not played:
            return False
        request_age_ms = (
            max(0, voice_time_us() - speech.started_at_us) // 1000 if speech.started_at_us else None
        )
        logger.info(
            "playback.started trace_id=%s unique_id=%s persona=%s request_age_ms=%s",
            speech.trace_id,
            unique_id,
            speech.persona,
            request_age_ms,
        )
        _record_metric("playback_started")

        timeout_s = float(os.getenv("PLAYBACK_TIMEOUT_S", "300"))
        try:
            await asyncio.wait_for(done.wait(), timeout=timeout_s)
        except asyncio.TimeoutError:
            logger.error(
                "playback.timeout trace_id=%s unique_id=%s timeout_s=%s",
                speech.trace_id,
                unique_id,
                timeout_s,
            )
            raise PlaybackError("playback_timeout")
        if playback_error is not None:
            logger.error(
                "playback.player_error trace_id=%s unique_id=%s error=%s",
                speech.trace_id,
                unique_id,
                playback_error,
            )
            raise PlaybackError("player_error") from playback_error
        logger.info("playback.finished trace_id=%s unique_id=%s", speech.trace_id, unique_id)
        _record_metric("playback_finished")
    finally:
        try:
            if played and not done.is_set():
                session.stop_playback(speech)
                try:
                    await asyncio.wait_for(done.wait(), timeout=1)
                except TimeoutError:
                    logger.warning("playback.stop_callback_missing trace_id=%s", speech.trace_id)
        finally:
            session.finish_playback(speech)
            # Discord's player owns the source once play() succeeds.
            if audio_source is not None and not played:
                audio_source.cleanup()
    return played


def _remove_opus_file(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning(
            "playback_worker.opus_cleanup_failed opus_path=%s",
            path,
            exc_info=True,
        )


async def playback_task(bot_instance, queue_name):
    """Play each claimed request once and record interrupted or failed playback."""
    queue = SpeechQueue(async_redis_client, queue_name, "playback")
    orderer = PlaybackOrderer()
    while True:
        try:
            raw, interrupted = await queue.receive()
            if raw is None:
                continue
            with request_id_context(raw_request_id(raw)):
                await _process_playback_job(
                    queue, raw, interrupted, bot_instance, orderer=orderer
                )
        except Exception:
            logger.exception("playback_worker.loop_error queue=%s", queue_name)
            await asyncio.sleep(1)  # Avoid spamming on continuous errors


async def _process_playback_job(queue, raw, interrupted, bot_instance, *, orderer=None):
    started = time.monotonic()
    try:
        job = PlaybackJob.decode(
            raw, room=bot_instance.voice_session.room, persona=bot_instance.persona
        )
    except (ValueError, KeyError, TypeError):
        await queue.dead_letter(raw, "invalid_job")
        await _record_playback_event(
            "playback", outcome="failure", started=started, error_type="InvalidJob"
        )
        return

    if orderer is not None:
        decision = orderer.classify(job)
        if decision == "duplicate":
            logger.info(
                "playback_worker.duplicate_chunk trace_id=%s unique_id=%s line_number=%s",
                job.speech.trace_id,
                job.unique_id,
                job.line_number,
            )
            _record_metric("playback_skipped")
            _remove_opus_file(job.opus_path)
            await queue.settle(raw)
            return
        if decision == "defer":
            # Rotate the out-of-order chunk to the back of the queue so the
            # missing earlier chunks can be claimed and played first.
            await queue.settle(raw, queue.name, raw)
            await asyncio.sleep(_ORDER_DEFER_SLEEP_S)
            return

    reason = None
    try:
        if interrupted:
            raise PlaybackError("playback_interrupted")
        if not os.path.isfile(job.opus_path):
            raise PlaybackError("missing_audio")
        played = await _play_item(bot_instance, job)
        if not played:
            _record_metric("playback_skipped")
    except PlaybackError as error:
        reason = str(error)
        _record_metric("playback_failed")
    except Exception:
        logger.exception("playback_worker.failed trace_id=%s", job.speech.trace_id)
        reason = "playback_failed"
        _record_metric("playback_failed")
    finally:
        _remove_opus_file(job.opus_path)
    if reason is None:
        await queue.settle(raw)
        await _record_playback_event(
            "playback",
            outcome="success" if played else "cancelled",
            started=started,
            guild_id=job.speech.room.guild_id,
            channel_id=job.speech.room.channel_id,
        )
    else:
        await queue.dead_letter(raw, reason, job)
        await _record_playback_event(
            "playback",
            outcome="failure",
            started=started,
            guild_id=job.speech.room.guild_id,
            channel_id=job.speech.room.channel_id,
            error_type=reason,
        )
    if orderer is not None:
        orderer.complete(job)


async def playback_derf_task(bot):
    """
    Wrapper for the playback task for the main bot.
    """
    await playback_task(bot, DERF_PLAYBACK_QUEUE)


async def playback_nic_task(bot):
    """
    Wrapper for the playback task for the nic_bot.
    """
    await playback_task(bot, NIC_PLAYBACK_QUEUE)
