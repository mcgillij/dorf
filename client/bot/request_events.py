"""Append-only, bounded request event log for the SSE transport.

Events are stored in Redis so an API process can stream them independently of
the bot worker and clients can reconnect with ``Last-Event-ID`` or ``since``.
The log holds metadata and reply text only for the request's TTL and never
writes event payloads to logs.
"""

from __future__ import annotations

import json
import logging
import re
import time

from bot.constants import (
    REQUEST_EVENT_KEY_PREFIX,
    REQUEST_EVENT_MAX,
    REQUEST_EVENT_SEQ_KEY_PREFIX,
    REQUEST_EVENT_TTL_S,
)

logger = logging.getLogger(__name__)

EVENT_TYPES = ("stage", "text_delta", "text_final", "tts_ready", "error")
_JOB_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _event_keys(request_id: str) -> tuple[str, str]:
    return (
        f"{REQUEST_EVENT_KEY_PREFIX}:{request_id}",
        f"{REQUEST_EVENT_SEQ_KEY_PREFIX}:{request_id}",
    )


async def publish_request_event(
    redis,
    request_id: str,
    event_type: str,
    *,
    max_events: int | None = None,
    ttl_s: int | None = None,
    **fields,
) -> dict | None:
    """Append one bounded event, returning the stored event or ``None``.

    Publishing is best-effort: stream consumers also read the unified request
    state, so a transient Redis failure must never break reply delivery.
    """
    if (
        not isinstance(request_id, str)
        or not _JOB_ID.fullmatch(request_id)
        or event_type not in EVENT_TYPES
    ):
        return None
    list_key, seq_key = _event_keys(request_id)
    limit = max(1, int(REQUEST_EVENT_MAX if max_events is None else max_events))
    ttl = max(1, int(REQUEST_EVENT_TTL_S if ttl_s is None else ttl_s))
    try:
        seq = await redis.incr(seq_key)
        if seq is None:
            return None
        event = {
            "id": int(seq),
            "type": event_type,
            "request_id": request_id,
            "timestamp": time.time(),
            **fields,
        }
        await redis.rpush(list_key, json.dumps(event))
        await redis.ltrim(list_key, -limit, -1)
        await redis.expire(list_key, ttl)
        await redis.expire(seq_key, ttl)
        return event
    except Exception as exc:
        log = logger.debug if isinstance(exc, AttributeError) else logger.warning
        log(
            "request_events.publish_failed request_id=%s type=%s error=%s",
            request_id,
            event_type,
            type(exc).__name__,
        )
        return None
