"""Persist the latest stop cutoff for each room and persona."""

import asyncio
import logging

from bot.constants import VOICE_STOP_KEY_PREFIX
from bot.redis_client import async_redis_client, redis_client
from bot.voice_jobs import SpeechRequest, VoiceRoom

logger = logging.getLogger(__name__)

# Compare on Redis so late or concurrent control messages cannot lower the cutoff.
_STORE_CUTOFF = """
local previous = redis.call('GET', KEYS[1])
if not previous or tonumber(previous) < tonumber(ARGV[1]) then
    redis.call('SET', KEYS[1], ARGV[1])
end
"""


def _stop_key(room: VoiceRoom, target: str) -> str:
    return f"{VOICE_STOP_KEY_PREFIX}:{room.guild_id}:{room.channel_id}:{target}"


async def record_stop(room: VoiceRoom, target: str, stopped_at_us: int) -> None:
    await asyncio.to_thread(
        redis_client.eval, _STORE_CUTOFF, 1, _stop_key(room, target), stopped_at_us
    )


async def stop_requested(speech: SpeechRequest) -> bool:
    keys = [_stop_key(speech.room, target) for target in ("all", speech.persona)]
    for attempt in range(2):
        try:
            async with asyncio.timeout(1):
                cutoffs = await async_redis_client.mget(keys)
            return any(cutoff is not None and speech.started_at_us <= int(cutoff) for cutoff in cutoffs)
        except Exception:
            if attempt == 0:
                await asyncio.sleep(0.1)
    # Never speak over a possible stop when both checks have failed.
    logger.warning("stop_flags.unavailable_suppressing_speech trace_id=%s", speech.trace_id)
    return True
