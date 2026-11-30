import asyncio
import json
import logging

from bot.constants import VOICE_CONTROL_DERF_QUEUE, VOICE_CONTROL_NIC_QUEUE
from bot.redis_client import async_redis_client, redis_client
from bot.voice_jobs import VoiceRoom, voice_time_us
from bot.workers.stop_flags import record_stop

logger = logging.getLogger(__name__)

CONTROL_QUEUES = {
    "derf": VOICE_CONTROL_DERF_QUEUE,
    "nic": VOICE_CONTROL_NIC_QUEUE,
}


async def _handle_stop(bot, data: dict) -> None:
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
    if not isinstance(stopped_at_us, int) or stopped_at_us <= 0:
        return

    # Set the in-process cutoff before yielding, so a stale Redis lookup
    # cannot start speech while the stop is being recorded.
    try:
        session.stop_speech(room, stopped_at_us)
    except Exception:
        logger.exception("voice_control.stop_player_failed trace_id=%s", data.get("trace_id"))
    await record_stop(room, target, stopped_at_us)

    if target == "all" and not data.get("forwarded"):
        peer = "nic" if persona == "derf" else "derf"
        forwarded = {**data, "stopped_at_us": stopped_at_us, "forwarded": True}
        await asyncio.to_thread(redis_client.lpush, CONTROL_QUEUES[peer], json.dumps(forwarded))

    logger.info(
        "voice_control.stop trace_id=%s target=%s guild_id=%s channel_id=%s",
        data.get("trace_id"),
        target,
        room.guild_id,
        room.channel_id,
    )


async def monitor_voice_control_queue(bot) -> None:
    queue = CONTROL_QUEUES[bot.persona]
    while True:
        try:
            # Producers LPUSH. Consume the oldest control message first.
            result = await async_redis_client.brpop(queue, timeout=30)
            if result:
                await _handle_stop(bot, json.loads(result[1]))
        except Exception:
            logger.exception("voice_control.loop_error queue=%s", queue)
            await asyncio.sleep(1)
