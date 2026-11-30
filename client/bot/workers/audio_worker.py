import os
import tempfile
import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from pydub import AudioSegment

from bot.redis_client import redis_client
from bot.voice_jobs import PlaybackJob, TTSJob
from bot.workers.stop_flags import stop_requested
from bot.tts import synthesize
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


def _synthesize_opus(text, tts_voice, output_dir) -> str:
    with tempfile.TemporaryDirectory(dir=output_dir) as workdir:
        wav_path = os.path.join(workdir, "speech.wav")
        synthesize(text, tts_voice, wav_path)
        with tempfile.NamedTemporaryFile(delete=False, suffix=".opus") as output:
            opus_path = output.name
        try:
            convert_wav_to_opus(wav_path, opus_path)
        except BaseException:
            _remove_opus(opus_path)
            raise
    return opus_path


def _discard_synthesis_result(future):
    if not future.cancelled() and future.exception() is None:
        _remove_opus(future.result())


def _publish_playback(queue, job: PlaybackJob) -> None:
    try:
        redis_client.lpush(queue, job.encode())
    except Exception:
        _remove_opus(job.opus_path)
        logger.exception("audio_worker.publish_failed trace_id=%s", job.speech.trace_id)
        return
    logger.info(
        "audio_worker.enqueued_playback trace_id=%s unique_id=%s",
        job.speech.trace_id,
        job.unique_id,
    )


async def _synthesize_job(job: TTSJob, bot, playback_queue_name, tts_voice, output_dir) -> None:
    speech = job.speech
    session = bot.voice_session
    if speech.persona != bot.persona or not session.has_listeners(speech.room):
        logger.info("audio_worker.no_destination_listeners trace_id=%s", speech.trace_id)
        return
    if speech.is_expired() or session.speech_cancelled(speech) or await stop_requested(speech):
        return

    loop = asyncio.get_running_loop()
    synthesis = loop.run_in_executor(
        _TTS_EXECUTOR, _synthesize_opus, job.text, tts_voice, output_dir
    )
    try:
        opus_path = await asyncio.shield(synthesis)
    except asyncio.CancelledError:
        # A running executor task can finish after its worker is cancelled.
        synthesis.add_done_callback(_discard_synthesis_result)
        raise

    transferred = False
    try:
        if speech.is_expired() or await stop_requested(speech) or session.speech_cancelled(speech):
            logger.info("audio_worker.cancelled trace_id=%s", speech.trace_id)
            return
        playback = PlaybackJob(job.unique_id, opus_path, speech)
        publication = loop.run_in_executor(None, _publish_playback, playback_queue_name, playback)
        # The publisher owns the artifact until Redis accepts it, even if the worker is cancelled.
        transferred = True
        await asyncio.shield(publication)
    finally:
        if not transferred:
            _remove_opus(opus_path)


async def audio_task(queue_name, playback_queue_name, tts_voice, bot_instance):
    output_dir = os.getenv("AUDIO_OUTPUT_DIR", "output")
    os.makedirs(output_dir, exist_ok=True)
    logger.info(
        "audio_worker.start queue=%s playback_queue=%s voice=%s provider=%s output_dir=%s",
        queue_name,
        playback_queue_name,
        tts_voice,
        TTS_PROVIDER,
        output_dir,
    )
    while True:
        try:
            task_data = await asyncio.to_thread(redis_client.rpop, queue_name)
            if not task_data:
                await asyncio.sleep(1)
                continue
            job = TTSJob.decode(
                task_data, room=bot_instance.voice_session.room, persona=bot_instance.persona
            )
            await _synthesize_job(job, bot_instance, playback_queue_name, tts_voice, output_dir)
        except Exception:
            logger.exception("audio_worker.loop_error queue=%s", queue_name)
            await asyncio.sleep(1)


async def nic_audio_task(bot):
    await audio_task(
        queue_name=NIC_AUDIO_QUEUE,
        playback_queue_name=NIC_PLAYBACK_QUEUE,
        tts_voice=TTS_VOICE_NICOLE,
        bot_instance=bot,
    )


async def derf_audio_task(bot):
    await audio_task(
        queue_name=DERF_AUDIO_QUEUE,
        playback_queue_name=DERF_PLAYBACK_QUEUE,
        tts_voice=TTS_VOICE,
        bot_instance=bot,
    )
