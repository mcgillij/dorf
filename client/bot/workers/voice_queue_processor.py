import asyncio
import json
import logging
import os
import time
from hashlib import sha256

from bot import preferences, server_config, voice_ops
from bot.config import AvatarState, CHAT_CHANNEL_ID
from bot.constants import (
    DERF_AUDIO_QUEUE,
    DERF_RESPONSE_QUEUE,
    DERF_SUMMARIZER_QUEUE,
    NIC_AUDIO_QUEUE,
    NIC_SUMMARIZER_QUEUE,
    VOICE_NIC_RESPONSE_QUEUE,
    VOICE_RESPONSE_DEAD_QUEUE,
)
from bot.pipelines.unified import RequestContext, run_unified_response_pipeline
from bot.log_context import raw_request_id, request_id_context
from bot.redis_client import async_redis_client
from bot.statemanager import avatar_activity
from bot.voice_jobs import VOICE_SPEECH_MAX_AGE_US, SpeechRequest, VoiceRoom
from bot.workers.speech_queue import SpeechQueue

logger = logging.getLogger(__name__)

ECHO_PROMPT_TO_CHAT = os.getenv("ECHO_PROMPT_TO_CHAT", "false").strip().lower() in (
    "1",
    "true",
    "yes",
)
MAX_PIPELINE_ATTEMPTS = 3
_CHECKPOINT_TTL_S = 24 * 60 * 60
_LEGACY_CHECKPOINT_FIELDS = (
    "llm_response", "chat_sent", "final_for_voice", "summary_sent", "tts_enqueued"
)


class CheckpointError(RuntimeError):
    pass


def _record_metric(metric: str) -> None:
    voice_ops.increment_metric(metric)


async def _record_voice_event(
    name,
    *,
    outcome,
    started=None,
    guild_id=None,
    channel_id=None,
    user_id=None,
    error_type=None,
):
    try:
        from bot import metrics as metrics_store

        duration_ms = (
            (time.perf_counter() - started) * 1000 if started is not None else None
        )
        await metrics_store.record_event_async(
            "voice",
            name,
            outcome=outcome,
            duration_ms=duration_ms,
            user_id=user_id,
            channel_id=channel_id,
            guild_id=guild_id,
            source="voice",
            error_type=error_type,
        )
    except Exception:
        logger.debug("voice_pipeline.metric_failed name=%s", name)


async def _retry_or_record(queue, raw, data, attempt, reason, started=None):
    _record_metric("responses_failed")
    await _record_voice_event(
        "response",
        outcome="failure",
        started=started,
        guild_id=data.get("guild_id"),
        channel_id=data.get("channel_id"),
        user_id=data.get("user_id"),
        error_type=reason,
    )
    if attempt < MAX_PIPELINE_ATTEMPTS:
        retry = {**data, "attempt": attempt + 1}
        await queue.settle(raw, queue.name, json.dumps(retry))
        logger.warning(
            "voice_pipeline.requeue queue=%s attempt=%s reason=%s", queue.name, attempt + 1, reason
        )
    else:
        failed = {**data, "attempt": attempt, "dead_reason": reason, "stage": "response"}
        await queue.settle(raw, VOICE_RESPONSE_DEAD_QUEUE, json.dumps(failed), limit=200)
        logger.error(
            "voice_pipeline.dead_letter queue=%s attempt=%s reason=%s", queue.name, attempt, reason
        )


async def _process_response(queue, raw, bot, summarizer_queue_name):
    started = time.perf_counter()
    session = bot.voice_session
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("Expected a response job object")
        unique_id = str(data["unique_id"]) if data["unique_id"] is not None else ""
        message = data["message"]
        attempt = int(data.get("attempt") or 1)
        started_at_us = int(data.get("started_at_us") or 0)
        if not unique_id or not isinstance(message, str) or not message.strip() or attempt < 1:
            raise ValueError("Invalid response job fields")
        room = VoiceRoom.from_payload(data, fallback=session.room)
    except (ValueError, TypeError, KeyError, OverflowError):
        failed = {"raw": raw, "dead_reason": "invalid_job", "stage": "response"}
        await queue.settle(raw, VOICE_RESPONSE_DEAD_QUEUE, json.dumps(failed), limit=200)
        _record_metric("responses_failed")
        await _record_voice_event(
            "response", outcome="failure", started=started, error_type="InvalidJob"
        )
        logger.warning("voice_pipeline.invalid_job queue=%s", queue.name)
        return

    trace_id = str(data.get("trace_id") or unique_id)
    data["trace_id"] = trace_id
    if room is None or room != session.room:
        logger.info("voice_pipeline.wrong_room trace_id=%s room=%s", trace_id, room)
        await queue.settle(raw)
        return

    user_id = data.get("user_id")
    if user_id is not None and await asyncio.to_thread(
        voice_ops.is_user_relay_suppressed, user_id
    ):
        logger.info("voice_pipeline.optout_discarded trace_id=%s queue=%s", trace_id, queue.name)
        _record_metric("responses_optout")
        await queue.settle(raw)
        return

    identity = sha256(f"{queue.name}\0{unique_id}".encode()).hexdigest()
    checkpoint_key = f"voice_response_progress:{identity}"
    recorded = await queue.redis.get(checkpoint_key)
    if recorded is None:
        progress = {key: data[key] for key in _LEGACY_CHECKPOINT_FIELDS if key in data}
    else:
        # Saved checkpoints are complete snapshots. Merging in legacy fields
        # could restore stale delivery flags after regenerating a blank reply.
        try:
            progress = json.loads(recorded)
            if not isinstance(progress, dict):
                raise ValueError("Expected a response checkpoint object")
        except ValueError:
            failed = {**data, "dead_reason": "invalid_checkpoint", "stage": "response"}
            await queue.settle(raw, VOICE_RESPONSE_DEAD_QUEUE, json.dumps(failed), limit=200)
            logger.warning("voice_pipeline.invalid_checkpoint trace_id=%s", trace_id)
            return
    if progress.get("completed"):
        await queue.settle(raw)
        return

    async def save_progress():
        try:
            await queue.redis.set(checkpoint_key, json.dumps(progress), ex=_CHECKPOINT_TTL_S)
        except Exception as error:
            raise CheckpointError("Voice response checkpoint could not be saved") from error

    channel = bot.get_channel(CHAT_CHANNEL_ID)
    if channel is None or getattr(getattr(channel, "guild", None), "id", None) != room.guild_id:
        await _retry_or_record(
            queue, raw, data, attempt, "channel_not_found", started=started
        )
        return

    persona = bot.persona
    speech = None
    max_age_us = await asyncio.to_thread(
        voice_ops.get_speech_max_age_us, default=VOICE_SPEECH_MAX_AGE_US
    )
    if session.has_listeners(room) and not await asyncio.to_thread(voice_ops.get_muted):
        expires_at_us = started_at_us + max_age_us if started_at_us else None
        speech = SpeechRequest(room, persona, trace_id, started_at_us, expires_at_us)
        if speech.is_expired():
            logger.info("voice_pipeline.speech_expired trace_id=%s", trace_id)
            _record_metric("responses_expired")
            speech = None
    audio_queue = NIC_AUDIO_QUEUE if persona == "nic" else DERF_AUDIO_QUEUE
    requested_language = data.get("language")
    if not isinstance(requested_language, str) or not requested_language.strip():
        requested_language = None
    user_language = None
    if data.get("user_id") is not None:
        try:
            async with asyncio.timeout(2.0):
                user_preferences = await asyncio.to_thread(
                    preferences.get_preferences, data.get("user_id")
                )
            user_language = user_preferences.language
        except Exception as error:
            logger.warning(
                "voice_pipeline.preferences_failed trace_id=%s error=%s",
                trace_id,
                type(error).__name__,
            )
    guild_language = None
    try:
        async with asyncio.timeout(2.0):
            guild_language = await asyncio.to_thread(
                server_config.get_guild_language, room.guild_id
            )
    except Exception as error:
        logger.warning(
            "voice_pipeline.guild_language_failed trace_id=%s error=%s",
            trace_id,
            type(error).__name__,
        )
    logger.info(
        "voice_pipeline.dispatch trace_id=%s unique_id=%s persona=%s audio_queue=%s",
        trace_id, unique_id, persona, audio_queue,
    )

    try:
        async with avatar_activity(bot, AvatarState.THINKING):
            await run_unified_response_pipeline(
                bot_instance=bot,
                send=channel.send,
                prompt_text=message,
                unique_id=unique_id,
                summarizer_queue_name=summarizer_queue_name,
                audio_queue_name=audio_queue,
                ctx=RequestContext(
                    trace_id=trace_id,
                    guild_id=room.guild_id,
                    channel_id=room.channel_id,
                    user_id=data.get("user_id"),
                    source="voice",
                    persona=persona,
                    speech=speech,
                    language=requested_language,
                    user_language=user_language,
                    guild_language=guild_language,
                ),
                echo_prompt_to_chat=ECHO_PROMPT_TO_CHAT,
                progress=progress,
                save_progress=save_progress,
            )
    except CheckpointError:
        # Keep the claim in Redis. The next pass resumes the last saved stage.
        raise
    except Exception as error:
        logger.exception("voice_pipeline.failed trace_id=%s queue=%s", trace_id, queue.name)
        await _retry_or_record(
            queue,
            raw,
            data,
            attempt,
            f"pipeline_error:{type(error).__name__}",
            started=started,
        )
    else:
        progress["completed"] = True
        await save_progress()
        await queue.settle(raw)
        _record_metric("responses_dispatched")
        await _record_voice_event(
            "response",
            outcome="success",
            started=started,
            guild_id=room.guild_id,
            channel_id=room.channel_id,
            user_id=data.get("user_id"),
        )


async def process_response_queue(queue_name, bot_instance, summarizer_queue_name):
    """Retain each claimed voice request until it succeeds or reaches its retry limit."""
    queue = SpeechQueue(async_redis_client, queue_name, "response")
    logger.info("Monitoring %s", queue_name)
    while True:
        try:
            raw, _ = await queue.receive()
            if raw is not None:
                with request_id_context(raw_request_id(raw)):
                    await _process_response(queue, raw, bot_instance, summarizer_queue_name)
        except Exception:
            logger.exception("voice_pipeline.loop_error queue=%s", queue_name)
            await asyncio.sleep(1)


async def monitor_nic_response_queue(bot):
    """Monitor the Redis voice response queue for Nic."""
    await process_response_queue(
        VOICE_NIC_RESPONSE_QUEUE,
        bot,
        NIC_SUMMARIZER_QUEUE,
    )


async def monitor_derf_response_queue(bot):
    """Monitor the Redis voice response queue."""
    await process_response_queue(DERF_RESPONSE_QUEUE, bot, DERF_SUMMARIZER_QUEUE)
