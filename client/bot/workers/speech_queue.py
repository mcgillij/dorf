"""Reliable claims and handoffs for the single worker on each speech queue."""

import json
import logging

from bot.constants import VOICE_SPEECH_DEAD_QUEUE

logger = logging.getLogger(__name__)

_DEAD_LETTER_LIMIT = 200
_SETTLE = """
if not redis.call('LPOS', KEYS[1], ARGV[1]) then return 0 end
if KEYS[2] and (not KEYS[3] or redis.call('EXISTS', KEYS[3]) == 0) then
    redis.call('LPUSH', KEYS[2], ARGV[2])
    if KEYS[3] then redis.call('SET', KEYS[3], '1', 'EX', 86400) end
    local limit = tonumber(ARGV[3])
    if limit > 0 then redis.call('LTRIM', KEYS[2], 0, limit - 1) end
end
redis.call('LREM', KEYS[1], -1, ARGV[1])
return 1
"""

# Consumers pop from the right end of the queue, so RPUSH puts a retry at the
# front where the next claim picks it up before later chunks.
_SETTLE_PRIORITY = """
if not redis.call('LPOS', KEYS[1], ARGV[1]) then return 0 end
if KEYS[2] and (not KEYS[3] or redis.call('EXISTS', KEYS[3]) == 0) then
    redis.call('RPUSH', KEYS[2], ARGV[2])
    if KEYS[3] then redis.call('SET', KEYS[3], '1', 'EX', 86400) end
    local limit = tonumber(ARGV[3])
    if limit > 0 then redis.call('LTRIM', KEYS[2], -limit, -1) end
end
redis.call('LREM', KEYS[1], -1, ARGV[1])
return 1
"""


class SpeechQueue:
    def __init__(self, redis, name: str, stage: str):
        self.redis = redis
        self.name = name
        self.stage = stage
        self.inflight = f"{name}:inflight"

    async def receive(self) -> tuple[str | None, bool]:
        pending = await self.redis.lindex(self.inflight, -1)
        if pending is not None:
            return pending, True
        raw = await self.redis.blmove(self.name, self.inflight, 30, src="RIGHT", dest="LEFT")
        return raw, False

    async def settle(
        self,
        raw: str,
        destination: str | None = None,
        payload: str = "",
        *,
        limit: int = 0,
        marker: str | None = None,
        priority: bool = False,
    ) -> None:
        keys = [self.inflight, destination] if destination is not None else [self.inflight]
        if marker is not None:
            keys.append(marker)
        script = _SETTLE_PRIORITY if priority else _SETTLE
        await self.redis.eval(script, len(keys), *keys, raw, payload, limit)

    async def dead_letter(
        self, raw: str, reason: str, job=None, extra: dict | None = None
    ) -> None:
        record = {
            "queue": self.name,
            "stage": self.stage,
            "dead_reason": reason,
            "raw": raw,
        }
        if job is not None:
            record.update(
                unique_id=job.unique_id,
                trace_id=job.speech.trace_id,
                attempt=getattr(job, "attempt", 1),
            )
        if extra:
            # Callers pass small JSON-safe fields (provider/voice/error_type).
            record.update(extra)
        await self.settle(raw, VOICE_SPEECH_DEAD_QUEUE, json.dumps(record), limit=_DEAD_LETTER_LIMIT)
        logger.warning(
            "speech_queue.dead_letter stage=%s queue=%s trace_id=%s reason=%s provider=%s voice=%s",
            self.stage,
            self.name,
            record.get("trace_id"),
            reason,
            record.get("provider"),
            record.get("voice"),
        )
