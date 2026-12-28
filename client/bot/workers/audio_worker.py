import os
import tempfile
import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
from time import perf_counter
from pydub import AudioSegment

from bot import language, personas
from bot.config import AvatarState
from bot.log_context import raw_request_id, request_id_context
from bot.redis_client import async_redis_client
from bot.statemanager import avatar_activity
from bot.voice_jobs import PlaybackJob, TTSJob
from bot.workers.speech_queue import SpeechQueue
from bot.workers.stop_flags import stop_requested
from bot.tts import synthesize
from bot.tts.health import (
    failure_metadata,
    publish_tts_error,
    start_tts_readiness,
    stop_tts_readiness,
)
from bot.constants import (
    DERF_AUDIO_QUEUE,
    DERF_PLAYBACK_QUEUE,
    NIC_AUDIO_QUEUE,
    NIC_PLAYBACK_QUEUE,
    TTS_PROVIDER,
    TTS_VOICE,
    TTS_VOICE_NICOLE,
)

logger = logging.getLogger(__name__)


async def _record_voice_audio_event(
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
                (perf_counter() - started) * 1000 if started is not None else None
            ),
            guild_id=guild_id,
            channel_id=channel_id,
            source="voice",
            error_type=error_type,
        )
    except Exception:
        logger.debug("audio_worker.metric_failed name=%s", name)


# Kokoro + audio conversion get a dedicated executor so they can't starve
# (or be starved by) redis ops and capture flushes on the default pool.
_TTS_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tts")


def convert_wav_to_opus(wav_path, opus_path):
    """Sync function to convert WAV to OPUS."""
    audio_segment = AudioSegment.from_wav(wav_path)
    audio_segment.export(opus_path, format="opus", parameters=["-b:a", "128k"])


def _remove_opus(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning("audio_worker.opus_cleanup_failed opus_path=%s", path, exc_info=True)


def _synthesize_opus(text, tts_voice, opus_path, lang=None) -> None:
    with tempfile.TemporaryDirectory(dir=os.path.dirname(opus_path)) as workdir:
        wav_path = os.path.join(workdir, "speech.wav")
        temporary_opus = os.path.join(workdir, "speech.opus")
        if lang:
            synthesize(text, tts_voice, wav_path, lang=lang)
        else:
            synthesize(text, tts_voice, wav_path)
        convert_wav_to_opus(wav_path, temporary_opus)
        os.replace(temporary_opus, opus_path)


def resolve_tts_voice(persona: str, fallback: str) -> str:
    """Return the configured persona voice, falling back to legacy constants."""
    try:
        configured = personas.get_persona(persona).voice
    except Exception as error:
        logger.warning(
            "audio_worker.persona_voice_fallback persona=%s error=%s",
            persona,
            type(error).__name__,
        )
        return fallback
    return configured or fallback


def _spoken_text(text: str, persona: str) -> str:
    """Bound spoken text with the persona's configured max_spoken_chars."""
    try:
        limit = personas.get_persona(persona).max_spoken_chars
    except Exception:
        return text
    if not limit or len(text) <= limit:
        return text
    return text[:limit].rstrip() or text[:limit]


async def _synthesize_job(job: TTSJob, bot, tts_voice, opus_path) -> bool:
    speech = job.speech
    session = bot.voice_session
    if speech.persona != bot.persona or not session.has_listeners(speech.room):
        logger.info("audio_worker.no_destination_listeners trace_id=%s", speech.trace_id)
        return False
    if speech.is_expired() or session.speech_cancelled(speech) or await stop_requested(speech):
        return False

    if not os.path.isfile(opus_path):
        started = perf_counter()
        loop = asyncio.get_running_loop()
        spoken = _spoken_text(job.text, speech.persona)
        tts_plan = await asyncio.to_thread(
            language.plan_tts_language,
            TTS_PROVIDER,
            tts_voice,
            speech.language,
        )
        if tts_plan.fallback_reason:
            logger.info(
                "audio_worker.tts_language_fallback trace_id=%s language=%s reason=%s",
                speech.trace_id,
                tts_plan.language or "auto",
                tts_plan.fallback_reason,
            )
        synth_args = [spoken, tts_plan.voice, opus_path]
        if tts_plan.lang:
            synth_args.append(tts_plan.lang)
        async with avatar_activity(bot, AvatarState.THINKING):
            await loop.run_in_executor(
                _TTS_EXECUTOR,
                _synthesize_opus,
                *synth_args,
            )
        logger.info(
            "audio_worker.synthesis_ready trace_id=%s unique_id=%s elapsed_ms=%d",
            speech.trace_id,
            job.unique_id,
            (perf_counter() - started) * 1000,
        )

    return not (
        speech.is_expired() or await stop_requested(speech) or session.speech_cancelled(speech)
    )


async def audio_task(queue_name, playback_queue_name, tts_voice, bot_instance):
    output_dir = os.path.abspath(
        os.path.join(os.getenv("AUDIO_OUTPUT_DIR", "output"), "discord-speech")
    )
    os.makedirs(output_dir, exist_ok=True)
    queue = SpeechQueue(async_redis_client, queue_name, "synthesis")
    logger.info(
        "audio_worker.start queue=%s playback_queue=%s voice=%s provider=%s output_dir=%s",
        queue_name,
        playback_queue_name,
        tts_voice,
        TTS_PROVIDER,
        output_dir,
    )
    readiness_task = start_tts_readiness(queue.redis, TTS_PROVIDER, tts_voice)
    try:
        while True:
            try:
                raw, _ = await queue.receive()
                if raw is None:
                    continue
                with request_id_context(raw_request_id(raw)):
                    await _process_audio_job(
                        queue, raw, bot_instance, tts_voice, output_dir,
                        queue_name, playback_queue_name,
                    )
            except Exception:
                logger.exception("audio_worker.loop_error queue=%s", queue_name)
                await asyncio.sleep(1)
    finally:
        await stop_tts_readiness(readiness_task)


async def _process_audio_job(
    queue, raw, bot_instance, tts_voice, output_dir, queue_name, playback_queue_name
):
    started = perf_counter()
    try:
        job = TTSJob.decode(
            raw, room=bot_instance.voice_session.room, persona=bot_instance.persona
        )
    except (ValueError, KeyError, TypeError):
        await queue.dead_letter(raw, "invalid_job")
        await _record_voice_audio_event(
            "tts", outcome="failure", started=started, error_type="InvalidJob"
        )
        return

    # Keep a complete artifact available if Redis loses a reply to the handoff.
    identity = f"{queue_name}\0{job.speech.trace_id}\0{job.unique_id}\0{job.line_number}"
    digest = sha256(identity.encode()).hexdigest()
    marker = f"voice_speech_published:{digest}"
    if await queue.redis.exists(marker):
        await queue.settle(raw)
        return
    opus_path = os.path.join(output_dir, f"{digest}.opus")
    try:
        ready = await _synthesize_job(job, bot_instance, tts_voice, opus_path)
    except Exception as e:
        metadata = failure_metadata(
            e, provider=TTS_PROVIDER, voice=tts_voice
        )
        logger.exception(
            "audio_worker.synthesis_failed trace_id=%s provider=%s voice=%s error=%s",
            job.speech.trace_id,
            metadata["provider"],
            metadata["voice"],
            metadata["error_type"],
        )
        _remove_opus(opus_path)
        await _record_voice_audio_event(
            "tts",
            outcome="failure",
            started=started,
            guild_id=job.speech.room.guild_id,
            channel_id=job.speech.room.channel_id,
            error_type=metadata["error_type"],
        )
        await publish_tts_error(
            queue.redis,
            provider=TTS_PROVIDER,
            voice=tts_voice,
            error=e,
            source="audio_worker",
            extra={
                "trace_id": job.speech.trace_id,
                "unique_id": job.unique_id,
            },
        )
        if job.attempt == 1 and not job.speech.is_expired():
            retry = replace(job, attempt=2)
            await queue.settle(raw, queue_name, retry.encode(), priority=True)
        else:
            await queue.dead_letter(
                raw, "synthesis_failed", job, extra=metadata
            )
        return

    if not ready:
        _remove_opus(opus_path)
        await _record_voice_audio_event(
            "tts",
            outcome="cancelled",
            started=started,
            guild_id=job.speech.room.guild_id,
            channel_id=job.speech.room.channel_id,
        )
        await queue.settle(raw)
        return
    playback = PlaybackJob(job.unique_id, opus_path, job.speech, job.line_number)
    await queue.settle(raw, playback_queue_name, playback.encode(), marker=marker)
    await _record_voice_audio_event(
        "tts",
        outcome="success",
        started=started,
        guild_id=job.speech.room.guild_id,
        channel_id=job.speech.room.channel_id,
    )
    logger.info(
        "audio_worker.enqueued_playback trace_id=%s unique_id=%s line_number=%s",
        job.speech.trace_id,
        job.unique_id,
        job.line_number,
    )


async def nic_audio_task(bot):
    await audio_task(
        queue_name=NIC_AUDIO_QUEUE,
        playback_queue_name=NIC_PLAYBACK_QUEUE,
        tts_voice=resolve_tts_voice("nic", TTS_VOICE_NICOLE),
        bot_instance=bot,
    )


async def derf_audio_task(bot):
    await audio_task(
        queue_name=DERF_AUDIO_QUEUE,
        playback_queue_name=DERF_PLAYBACK_QUEUE,
        tts_voice=resolve_tts_voice("derf", TTS_VOICE),
        bot_instance=bot,
    )
