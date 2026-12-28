import asyncio
import json
import logging

from bot import voice_ops
from bot.constants import VOICE_CONTROL_DERF_QUEUE, VOICE_CONTROL_NIC_QUEUE
from bot.log_context import raw_request_id, request_id_context
from bot.redis_client import async_redis_client
from bot.voice_jobs import VoiceRoom, voice_time_us
from bot.workers.speech_queue import SpeechQueue
from bot.workers.stop_flags import record_stop

logger = logging.getLogger(__name__)

CONTROL_QUEUES = {
    "derf": VOICE_CONTROL_DERF_QUEUE,
    "nic": VOICE_CONTROL_NIC_QUEUE,
}


async def _handle_stop(bot, data: dict) -> tuple[str, str, str] | None:
    persona = bot.persona
    target = str(data.get("target") or persona).lower()
    if str(data.get("action") or "").lower() != "stop" or target not in (persona, "all"):
        return

    session = bot.voice_session
    room = VoiceRoom.from_payload(data, fallback=session.room)
    if room is None or room != session.room or room.guild_id <= 0 or room.channel_id <= 0:
        logger.info("voice_control.wrong_room trace_id=%s", data.get("trace_id"))
        return

    stopped_at_us = data.get("stopped_at_us")
    if stopped_at_us is None:
        stopped_at_us = voice_time_us()
    if type(stopped_at_us) is not int or stopped_at_us <= 0:
        return

    trace_id = data.get("trace_id")
    user_id = data.get("user_id")

    # Set the in-process cutoff before yielding, so a stale Redis lookup
    # cannot start speech while the stop is being recorded.
    try:
        session.stop_speech(room, stopped_at_us)
    except Exception:
        logger.exception("voice_control.stop_player_failed trace_id=%s", trace_id)
    try:
        await record_stop(room, target, stopped_at_us)
    except Exception as exc:
        logger.warning(
            "voice_control.record_stop_failed trace_id=%s error=%s",
            trace_id,
            type(exc).__name__,
        )
        raise
    try:
        voice_ops.increment_metric("voice_stops")
    except Exception as exc:
        logger.warning(
            "voice_control.metric_failed metric=voice_stops error=%s",
            type(exc).__name__,
        )

    logger.info(
        "voice_control.stop trace_id=%s target=%s user_id=%s guild_id=%s channel_id=%s stopped_at_us=%s",
        trace_id,
        target,
        user_id,
        room.guild_id,
        room.channel_id,
        stopped_at_us,
    )
    if data.get("barge_in"):
        logger.info(
            "voice.barge_in_stopped trace_id=%s user_id=%s persona=%s stopped_at_us=%s",
            trace_id,
            user_id,
            target,
            stopped_at_us,
        )
    if target == "all" and not data.get("forwarded"):
        peer = "nic" if persona == "derf" else "derf"
        forwarded = {**data, "stopped_at_us": stopped_at_us, "forwarded": True}
        marker = f"voice_stop_forwarded:{room.guild_id}:{room.channel_id}:{peer}:{stopped_at_us}"
        return CONTROL_QUEUES[peer], json.dumps(forwarded), marker
    return None


async def _process_control(bot, queue: SpeechQueue, raw: str) -> None:
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        await queue.dead_letter(raw, "invalid_job")
        return
    if data.get("stopped_at_us") is None:
        # Legacy producers had no timestamp. Freeze it before applying the
        # stop so a restarted worker cannot cancel later requests on replay.
        data["stopped_at_us"] = voice_time_us()
        raw = json.dumps(data)
        await queue.redis.lset(queue.inflight, -1, raw)

    forward = await _handle_stop(bot, data)
    if forward is None:
        await queue.settle(raw)
    else:
        destination, payload, marker = forward
        await queue.settle(raw, destination, payload, marker=marker)


async def monitor_voice_control_queue(bot) -> None:
    queue = SpeechQueue(async_redis_client, CONTROL_QUEUES[bot.persona], "control")
    while True:
        try:
            # Producers LPUSH. Consume the oldest control message first.
            raw, _ = await queue.receive()
            if raw is not None:
                with request_id_context(raw_request_id(raw)):
                    await _process_control(bot, queue, raw)
        except Exception:
            logger.exception("voice_control.loop_error queue=%s", queue.name)
            await asyncio.sleep(1)
