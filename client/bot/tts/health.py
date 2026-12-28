"""TTS readiness and failure markers for workers and /api/health.

Redis keys (JSON UTF-8 strings; every write tolerates Redis errors so a
health-bookkeeping outage never kills a worker):

- tts_ready:{provider}
    Present while a worker that warmed the active primary provider is alive.
    Value: {"status": "ready", "provider": str, "voice": str,
            "owner": str, "warmed_at": float}
    TTL: TTS_READY_TTL_S (15s), refreshed every TTS_HEARTBEAT_INTERVAL_S (5s).
    On graceful shutdown it is deleted only if the stored value still matches
    this worker's payload (Lua compare-and-delete, like worker_ready:*).
    A failed warm-up is retried every TTS_WARMUP_RETRY_INTERVAL_S (30s).

- tts_error:{provider}
    Last bounded failure marker from warm-up or synthesis.
    Value: {"provider": str, "voice": str, "error_type": str,
            "message": str (<=200 chars), "time": float, "source": str}
    TTL: TTS_ERROR_TTL_S (300s).

- pet_tts_error:{unique_id}
    Optional per-request pet synthesis failure marker; same shape plus any
    bounded extra fields such as "unique_id".
    TTL: PET_TTS_ERROR_TTL_S (600s, matching pet_tts:{id}).

Importing this module never imports a backend (torch/kokoro): warm-up runs
through bot.tts.warm_up_provider() inside a worker thread.
"""
import asyncio
import json
import logging
import time
import uuid

import bot.tts as tts_pkg
from bot.constants import (
    PET_TTS_ERROR_TTL_S,  # noqa: F401 - re-exported for callers/tests
    TTS_ERROR_KEY_PREFIX,
    TTS_ERROR_TTL_S,
    TTS_READY_KEY_PREFIX,
    TTS_READY_TTL_S,
)

logger = logging.getLogger(__name__)

TTS_HEARTBEAT_INTERVAL_S = 5
TTS_WARMUP_RETRY_INTERVAL_S = 30
TTS_ERROR_MESSAGE_MAX = 200

_CLEAR_READY = """
if redis.call('GET', KEYS[1]) == ARGV[1] then redis.call('DEL', KEYS[1]) end
"""


def tts_ready_key(provider: str) -> str:
    return f"{TTS_READY_KEY_PREFIX}:{provider}"


def tts_error_key(provider: str) -> str:
    return f"{TTS_ERROR_KEY_PREFIX}:{provider}"


def pet_tts_error_key(unique_id: str) -> str:
    return f"pet_tts_error:{unique_id}"


def failure_metadata(error: BaseException, *, provider: str, voice: str) -> dict:
    """Bounded provider/voice/error info for logs and dead-letter records."""
    if isinstance(error, tts_pkg.TTSSynthesisError):
        metadata = {
            "provider": error.provider or provider,
            "voice": error.voice or voice,
            "error_type": error.error_type,
            "attempts": [
                {
                    "provider": attempt.get("provider", ""),
                    "error_type": attempt.get("error_type", ""),
                    "message": str(attempt.get("message", ""))[:TTS_ERROR_MESSAGE_MAX],
                }
                for attempt in error.attempts[:4]
            ],
        }
        return metadata
    return {
        "provider": provider,
        "voice": voice,
        "error_type": type(error).__name__,
    }


def failure_record(
    provider: str,
    voice: str,
    error: BaseException,
    *,
    source: str = "",
    extra: dict | None = None,
) -> dict:
    error_type = getattr(error, "error_type", None) or type(error).__name__
    record = {
        "provider": str(provider or ""),
        "voice": str(voice or ""),
        "error_type": str(error_type),
        "message": str(error)[:TTS_ERROR_MESSAGE_MAX],
        "time": time.time(),
        "source": str(source or "")[:64],
    }
    if extra:
        for key, value in extra.items():
            if key in record or len(record) >= 16:
                continue
            if value is None or isinstance(value, (str, int, float, bool)):
                record[str(key)[:64]] = (
                    value[:TTS_ERROR_MESSAGE_MAX] if isinstance(value, str) else value
                )
            else:
                record[str(key)[:64]] = str(value)[:TTS_ERROR_MESSAGE_MAX]
    return record


async def publish_tts_error(
    redis,
    *,
    provider: str,
    voice: str,
    error: BaseException,
    source: str = "",
    key: str | None = None,
    ttl: int | None = None,
    extra: dict | None = None,
) -> dict:
    """Store a bounded failure marker; Redis failures are logged, not raised."""
    record = failure_record(provider, voice, error, source=source, extra=extra)
    target = key or tts_error_key(provider)
    expiry = ttl or TTS_ERROR_TTL_S
    try:
        await redis.set(target, json.dumps(record, separators=(",", ":")), ex=expiry)
    except Exception:
        logger.warning("tts.error_publish_failed key=%s provider=%s", target, provider)
    return record


async def validate_configured_voices(
    redis,
    provider: str,
    voices,
    *,
    source: str = "startup",
    extra: dict | None = None,
) -> list[dict]:
    """Validate configured voice IDs; publish bounded errors for bad ones.

    Never raises: invalid voices are logged and reported through the
    provider's tts_error marker so an unrelated bot startup is not killed.
    Returns the list of invalid-voice issue dictionaries.
    """
    issues: list[dict] = []
    for voice in voices:
        if not isinstance(voice, str) or not voice.strip():
            continue
        try:
            await asyncio.to_thread(tts_pkg.validate_voice, provider, voice)
        except Exception as exc:
            issue = {
                "provider": provider,
                "voice": voice,
                "error_type": type(exc).__name__,
                "message": str(exc)[:TTS_ERROR_MESSAGE_MAX],
            }
            issues.append(issue)
            logger.error(
                "tts.invalid_voice provider=%s voice=%s error=%s message=%s",
                provider,
                voice,
                type(exc).__name__,
                str(exc)[:TTS_ERROR_MESSAGE_MAX],
            )
            record_extra = dict(extra or {})
            record_extra.setdefault("error_type", issue["error_type"])
            await publish_tts_error(
                redis,
                provider=provider,
                voice=voice,
                error=exc,
                source=source,
                extra=record_extra,
            )
    return issues


async def _publish_persona_voice_issues(
    redis, provider: str, *, source: str = "startup"
) -> list[dict]:
    """Validate configured persona voices and publish bounded error markers."""
    try:
        issues = await asyncio.to_thread(tts_pkg.validate_persona_voices, provider)
    except Exception:
        logger.warning("tts.persona_voice_validation_failed provider=%s", provider)
        return []
    for issue in issues[:8]:
        logger.error(
            "tts.invalid_persona_voice provider=%s persona=%s voice=%s error=%s message=%s",
            provider,
            issue.get("persona", ""),
            issue.get("voice", ""),
            issue.get("error_type", ""),
            str(issue.get("message", ""))[:TTS_ERROR_MESSAGE_MAX],
        )
        error = ValueError(str(issue.get("message", ""))[:TTS_ERROR_MESSAGE_MAX])
        error.error_type = issue.get("error_type") or "ValueError"
        await publish_tts_error(
            redis,
            provider=provider,
            voice=str(issue.get("voice", "")),
            error=error,
            source=source,
            extra={"persona": str(issue.get("persona", ""))},
        )
    return issues


async def warm_up_and_publish(
    redis,
    provider: str,
    voice: str,
    *,
    owner: str = "",
    source: str = "warmup",
) -> str | None:
    """Warm one provider off the event loop, then publish ready or error.

    Also validates the configured voice ID and persona voices; invalid voice
    IDs publish bounded tts_error markers and fail active-voice warm-up
    without crashing unrelated bot startup. Returns the ready-key payload on
    success (even if Redis is down) or None when warm-up failed and an error
    marker was attempted.
    """
    owner = owner or uuid.uuid4().hex
    try:
        await asyncio.to_thread(tts_pkg.warm_up_provider, provider, voice)
    except Exception as exc:
        logger.error(
            "tts.warmup_failed provider=%s voice=%s error=%s message=%s",
            provider,
            voice,
            type(exc).__name__,
            str(exc)[:TTS_ERROR_MESSAGE_MAX],
        )
        await publish_tts_error(
            redis, provider=provider, voice=voice, error=exc, source=source
        )
        return None

    payload = json.dumps(
        {
            "status": "ready",
            "provider": provider,
            "voice": voice,
            "owner": owner,
            "warmed_at": time.time(),
        },
        separators=(",", ":"),
    )
    try:
        await redis.set(tts_ready_key(provider), payload, ex=TTS_READY_TTL_S)
    except Exception:
        logger.warning(
            "tts.ready_publish_failed provider=%s voice=%s", provider, voice
        )
    if provider == getattr(tts_pkg, "TTS_PROVIDER", provider):
        await _publish_persona_voice_issues(redis, provider, source="startup")
    return payload


async def tts_readiness_loop(
    redis,
    provider: str,
    voice: str,
    *,
    owner: str | None = None,
    heartbeat_interval: float | None = None,
    retry_interval: float | None = None,
    sleep=asyncio.sleep,
) -> None:
    """Warm provider, publish tts_ready state, and refresh its TTL until cancelled."""
    owner = owner or uuid.uuid4().hex
    heartbeat = (
        TTS_HEARTBEAT_INTERVAL_S if heartbeat_interval is None else heartbeat_interval
    )
    retry = TTS_WARMUP_RETRY_INTERVAL_S if retry_interval is None else retry_interval
    ready_payload = None
    try:
        while True:
            if ready_payload is None:
                ready_payload = await warm_up_and_publish(
                    redis, provider, voice, owner=owner
                )
                if ready_payload is None:
                    await sleep(retry)
                    continue
            await sleep(heartbeat)
            try:
                await redis.set(
                    tts_ready_key(provider), ready_payload, ex=TTS_READY_TTL_S
                )
            except Exception:
                logger.warning("tts.heartbeat_failed provider=%s", provider)
    finally:
        if ready_payload is not None:
            try:
                async with asyncio.timeout(1):
                    await redis.eval(
                        _CLEAR_READY, 1, tts_ready_key(provider), ready_payload
                    )
            except Exception:
                # The TTL clears the last heartbeat if Redis is unavailable.
                logger.warning("tts.heartbeat_cleanup_failed provider=%s", provider)


def start_tts_readiness(redis, provider: str, voice: str, *, owner: str | None = None):
    """Start the readiness/heartbeat task for a worker."""
    return asyncio.create_task(
        tts_readiness_loop(redis, provider, voice, owner=owner),
        name=f"tts-readiness:{provider}",
    )


async def stop_tts_readiness(task) -> None:
    """Cancel the readiness task and wait for its compare-and-delete cleanup."""
    if task is None:
        return
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
