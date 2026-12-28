import asyncio
import json
import logging
import math
import os
import re
import tempfile
import time
import uuid
import wave
from hashlib import sha256
from pathlib import Path
from stat import S_ISREG

from bot import history, memory, preferences
from bot.log_context import raw_request_id, request_id_context
from bot.config import discord_diagnostics_allowed
from bot.constants import (
    DERF_RESPONSE_KEY,
    DERF_RESPONSE_KEY_PREFIX,
    NIC_RESPONSE_KEY,
    NIC_RESPONSE_KEY_PREFIX,
    PET_CHECK_QUEUE,
    PET_RESPONSE_KEY_PREFIX,
    PET_RESULT_KEY_PREFIX,
    PET_STAGE_KEY_PREFIX,
    PET_TTS_KEY_PREFIX,
    PET_TTS_QUEUE,
    PET_TTS_TTL_S,
    RESPONSE_TTL_S,
    TTS_PROVIDER,
    TTS_VOICE,
    VOICE_RESPONSE_DEAD_QUEUE,
    WORKER_READY_KEY_PREFIX,
    WORKER_READY_TTL_S,
)
from bot.redis_client import async_redis_client
from bot.lms import query_with_tools
from bot.tools.context import build_tool_context, use_tool_context
from bot.tools.intents import uses_tools
from bot.tools.links import collect_tool_links, extract_links
from bot.tools.pet_cards import CHECKS
from bot.tools.selection import (
    model_tool_selection_eligible,
    model_tool_selection_enabled,
)
from bot.tts import synthesize
from bot.tts.health import (
    PET_TTS_ERROR_TTL_S,
    failure_metadata,
    pet_tts_error_key,
    publish_tts_error,
    start_tts_readiness,
    stop_tts_readiness,
)
from bot.workers.speech_queue import SpeechQueue

logger = logging.getLogger(__name__)

_PET_AUDIO_SWEEP_INTERVAL_S = 60
_PET_AUDIO_GRACE_S = 60
_RESPONSE_TTL_S = RESPONSE_TTL_S
_WORKER_READY_TTL_S = WORKER_READY_TTL_S
_CLEAR_READINESS = """
if redis.call('GET', KEYS[1]) == ARGV[1] then redis.call('DEL', KEYS[1]) end
"""
_JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_PUBLISH_RESULT = """
if not redis.call('LPOS', KEYS[1], ARGV[1]) then return 0 end
if redis.call('EXISTS', KEYS[3]) == 0 then
    if KEYS[4] then redis.call('LPUSH', KEYS[4], ARGV[4]) end
    redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3])
    if KEYS[3] ~= KEYS[2] then
        redis.call('SET', KEYS[3], '1', 'EX', ARGV[3])
    end
end
redis.call('LREM', KEYS[1], -1, ARGV[1])
return 1
"""


async def _record_invalid_job(queue, raw):
    record = {"raw": raw, "queue": queue.name, "stage": queue.stage, "dead_reason": "invalid_job"}
    await queue.settle(raw, VOICE_RESPONSE_DEAD_QUEUE, json.dumps(record), limit=200)
    logger.warning("response_worker.invalid_job queue=%s", queue.name)


async def _publish_result(queue, raw, key, value, ttl, *, marker=None, pet_audio=None):
    keys = [queue.inflight, key, marker or key]
    if pet_audio is not None:
        keys.append(PET_TTS_QUEUE)
    await queue.redis.eval(_PUBLISH_RESULT, len(keys), *keys, raw, value, ttl, pet_audio or "")


async def _answer_request(queue, raw, response_key_prefix, bot):
    mobile_id = None
    try:
        task = json.loads(raw)
        unique_id = str(task["unique_id"]) if task["unique_id"] is not None else ""
        if not _JOB_ID.fullmatch(unique_id):
            raise ValueError("Invalid response job ID")
        mobile = task.get("source") == "android"
        if mobile:
            mobile_id = unique_id
        queued_at = float(task.get("queued_at", time.time()))
        deadline = float(task.get("deadline", queued_at + 120))
        if not math.isfinite(queued_at) or not math.isfinite(deadline):
            raise ValueError("Invalid response job timing")
        message = task["message"]
        if not isinstance(message, str) or not message.strip():
            raise ValueError("Invalid response job")
        context = task.get("context") if mobile else None
        # Mirror the submission limits before advancing the stage. An invalid
        # claim left in flight would be picked up ahead of every subsequent job.
        if context is not None and (
            not isinstance(context, dict) or not all(
                isinstance(context.get(key), str) and len(context[key]) <= limit
                for key, limit in (("question", 1000), ("answer", 4000))
            )
        ):
            raise ValueError("Invalid mobile context")
    except (ValueError, TypeError, KeyError, OverflowError):
        if mobile_id:
            # Retrying a failed settlement must never overwrite a saved answer.
            await queue.redis.set(
                f"{PET_RESULT_KEY_PREFIX}:{mobile_id}",
                json.dumps({"response": "", "speech_on_demand": True}),
                nx=True, ex=_RESPONSE_TTL_S,
            )
        await _record_invalid_job(queue, raw)
        return

    digest = sha256(f"{queue.name}\0{unique_id}".encode()).hexdigest()
    marker = f"text_response_published:{digest}"
    if await queue.redis.exists(marker):
        await queue.settle(raw)
        return

    started = time.time()
    persona = getattr(bot, "persona", None) or (
        "nic" if response_key_prefix == NIC_RESPONSE_KEY else "derf"
    )
    source = task.get("source")
    pet_source = source in ("godot", "android")
    scope = None
    has_prior = False
    try:
        resolve_timeout = max(0.1, min(5.0, deadline - started))
        async with asyncio.timeout(resolve_timeout):
            if pet_source:
                scope = await asyncio.to_thread(
                    memory.resolve_pet_scope, persona, source, task.get("session_id")
                )
            elif "source" not in task:
                scope = await asyncio.to_thread(
                    memory.resolve_text_scope,
                    persona,
                    task.get("discord_guild_id"),
                    task.get("discord_channel_id"),
                    task.get("discord_author_id"),
                )
            if context is not None and scope is not None:
                has_prior = await asyncio.to_thread(
                    history.has_history,
                    scope.conversation_id,
                    exclude_turn_id=unique_id,
                )
    except Exception as e:
        logger.error(
            "response_worker.memory_resolve_failed queue=%s unique_id=%s error=%s",
            queue.name, unique_id, type(e).__name__,
        )
        has_prior = False

    user_preferences = None
    if task.get("discord_author_id") is not None:
        try:
            pref_timeout = max(0.1, min(2.0, deadline - time.time()))
            async with asyncio.timeout(pref_timeout):
                user_preferences = await asyncio.to_thread(
                    preferences.get_preferences, task.get("discord_author_id")
                )
        except Exception as e:
            logger.warning(
                "response_worker.preferences_failed queue=%s unique_id=%s error=%s",
                queue.name, unique_id, type(e).__name__,
            )
            user_preferences = None
    tool_context = build_tool_context(task, persona, user_preferences)

    # Only the trusted Discord/API producers set this flag. Older jobs and
    # requests from the unauthenticated desktop mode get public tools only.
    allow_diagnostics = task.get("allow_diagnostics") is True
    if "source" not in task:
        allow_diagnostics = allow_diagnostics and discord_diagnostics_allowed(task.get("discord_author_id"))
    check = CHECKS.get(message.strip().casefold()) if mobile and allow_diagnostics and not context else None
    if mobile:
        await queue.redis.set(f"{PET_STAGE_KEY_PREFIX}:{unique_id}", check[0] if check else "working", ex=_RESPONSE_TTL_S)
    question = message
    if context and not has_prior:
        message = (
            f"Earlier question: {context['question']}\nEarlier reply: {context['answer']}\n"
            f"Follow-up question: {question}"
        )

    async def chat():
        if scope is not None:
            return await bot.llm.get_response(
                message,
                conversation_id=scope.conversation_id,
                turn_id=unique_id,
                guild_id=task.get("discord_guild_id"),
                channel_id=task.get("discord_channel_id"),
                user_id=task.get("discord_author_id"),
                author_name=task.get("discord_author_name"),
                source=source if pet_source else "text",
            )
        return await bot.llm.get_response(message)

    async def answer():
        if check:
            return await check[1]()
        if queue.name == PET_CHECK_QUEUE:
            raise ValueError("Only built-in cards are accepted on the check queue")
        if uses_tools(question):
            try:
                result = await query_with_tools(
                    message, allow_diagnostics=allow_diagnostics
                )
                if isinstance(result, str) and result.strip():
                    return result, None
                logger.error(
                    "response_worker.tool_path_failed queue=%s unique_id=%s error=EmptyResponse",
                    queue.name, unique_id,
                )
            except Exception as e:
                logger.error(
                    "response_worker.tool_path_failed queue=%s unique_id=%s error=%s",
                    queue.name, unique_id, type(e).__name__,
                )
        elif (
            model_tool_selection_enabled()
            and model_tool_selection_eligible(
                source=source, allow_diagnostics=allow_diagnostics
            )
        ):
            try:
                # Leave part of the request budget for normal chat fallback if
                # the optional model tool path stalls or returns nothing.
                tool_budget = max(0.05, remaining * 0.6)
                async with asyncio.timeout(tool_budget):
                    result = await query_with_tools(
                        message,
                        allow_diagnostics=allow_diagnostics,
                        optional=True,
                    )
                if isinstance(result, str) and result.strip():
                    return result, None
                logger.warning(
                    "response_worker.tool_selection_failed queue=%s unique_id=%s error=EmptyResponse",
                    queue.name, unique_id,
                )
            except Exception as e:
                logger.warning(
                    "response_worker.tool_selection_failed queue=%s unique_id=%s error=%s",
                    queue.name, unique_id, type(e).__name__,
                )
        return await chat(), None

    remaining = min(120, deadline - started)
    card = None
    collected_tool_links: list[str] = []
    try:
        if remaining <= 0:
            raise TimeoutError
        # One budget includes queue wait, tools, fallback, retries and backoff.
        with collect_tool_links() as collected_tool_links:
            async with asyncio.timeout(remaining):
                with use_tool_context(tool_context):
                    response, card = await answer()
        if not isinstance(response, str) or not response.strip():
            raise ValueError("Expected nonempty model response text")
    except Exception as e:
        logger.error(
            "response_worker.llm_failed queue=%s unique_id=%s error=%s",
            queue.name, unique_id, type(e).__name__,
        )
        response, card = "", None
    logger.info(
        "response_worker.finished queue=%s unique_id=%s wait_s=%.3f execution_s=%.3f",
        queue.name, unique_id, max(0, started - queued_at), time.time() - started,
    )

    pet_audio = None
    if task.get("source") == "godot":
        response_key_prefix = PET_RESPONSE_KEY_PREFIX
        pet_audio = json.dumps({
            "unique_id": unique_id,
            "response": response,
            "expires_at": time.time() + PET_TTS_TTL_S,
        })
    if mobile:
        result = {"response": response, "speech_on_demand": True}
        if card is not None:
            result["card"] = card
        links = extract_links(response, collected_tool_links)
        if links:
            result["links"] = links
        response = json.dumps(result)
        response_key_prefix = "pet_result"
    key = f"{response_key_prefix}:{unique_id}"
    await _publish_result(queue, raw, key, response, _RESPONSE_TTL_S, marker=marker, pet_audio=pet_audio)


async def process_response_queue(queue_name, response_key_prefix, bot):
    """Retain the request until its result and any pet audio job are published."""
    queue = SpeechQueue(async_redis_client, queue_name, "text_response")
    heartbeat = asyncio.create_task(_publish_worker_readiness(queue))
    try:
        while True:
            try:
                raw, _ = await queue.receive()
                if raw is not None:
                    with request_id_context(raw_request_id(raw)):
                        await _answer_request(queue, raw, response_key_prefix, bot)
            except Exception:
                logger.exception("response_worker.loop_error queue=%s", queue_name)
                await asyncio.sleep(1)
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)


async def _publish_worker_readiness(queue):
    key = f"{WORKER_READY_KEY_PREFIX}:{queue.name}"
    owner = uuid.uuid4().hex
    try:
        while True:
            try:
                await queue.redis.set(key, owner, ex=_WORKER_READY_TTL_S)
            except Exception:
                logger.warning("response_worker.heartbeat_failed queue=%s", queue.name)
            await asyncio.sleep(_WORKER_READY_TTL_S / 3)
    finally:
        try:
            async with asyncio.timeout(1):
                await queue.redis.eval(_CLEAR_READINESS, 1, key, owner)
        except Exception:
            # The TTL clears the last heartbeat if Redis is unavailable during shutdown.
            logger.warning("response_worker.heartbeat_cleanup_failed queue=%s", queue.name)


def _valid_wav(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
        with wave.open(str(path)) as wav:
            frames = wav.getnframes()
            if not frames:
                return False
            wav.setpos(frames - 1)
            return len(wav.readframes(1)) == wav.getsampwidth() * wav.getnchannels()
    except (EOFError, OSError, wave.Error):
        return False


def _write_pet_wav(response, path):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as scratch:
        pending_path = os.path.join(scratch, "speech.wav")
        synthesize(response, TTS_VOICE, pending_path)
        if not _valid_wav(Path(pending_path)):
            raise ValueError("Synthesis produced an invalid WAV")
        os.replace(pending_path, path)


def _pet_audio_directory() -> Path:
    return Path(os.getenv("AUDIO_OUTPUT_DIR", "output")).resolve() / "pet-speech"


def _expired_pet_wavs(directory: Path, cutoff: float) -> list[tuple[Path, str]]:
    if directory.is_symlink():
        return []
    candidates = []
    for path in directory.glob("pet_*.wav"):
        unique_id = path.stem.removeprefix("pet_")
        if not _JOB_ID.fullmatch(unique_id):
            continue
        try:
            metadata = path.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        if S_ISREG(metadata.st_mode) and metadata.st_mtime <= cutoff:
            candidates.append((path, f"{PET_TTS_KEY_PREFIX}:{unique_id}"))
    return candidates


async def _sweep_pet_audio(redis) -> None:
    cutoff = time.time() - PET_TTS_TTL_S - _PET_AUDIO_GRACE_S
    candidates = await asyncio.to_thread(_expired_pet_wavs, _pet_audio_directory(), cutoff)
    if not candidates:
        return
    statuses = await redis.mget([key for _, key in candidates])
    removed = 0
    for (path, _), status in zip(candidates, statuses, strict=True):
        if status is None:
            try:
                await asyncio.to_thread(path.unlink, missing_ok=True)
                removed += 1
            except OSError:
                logger.warning("response_worker.pet_tts_unlink_failed path=%s", path, exc_info=True)
    if removed:
        logger.info("response_worker.pet_tts_swept count=%s", removed)


# A stale retry and a new attempt use the same filename. Only the holder
# of the current request marker may publish. Desktop jobs have no marker,
# and old mobile jobs used the literal "1" instead of an attempt ID.
_PUBLISH_SPEECH = """
if not redis.call('LPOS', KEYS[1], ARGV[1]) then return 0 end
local current = redis.call('GET', KEYS[3]) or ''
local matches = current == ARGV[4] or (current == '1' and ARGV[4] == '')
local published = 0
if matches and redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3], 'NX') then
    if current ~= '' then redis.call('EXPIRE', KEYS[3], ARGV[3]) end
    published = 1
end
redis.call('LREM', KEYS[1], -1, ARGV[1])
return published
"""


async def _serve_pet_tts(queue, raw):
    try:
        task = json.loads(raw)
        unique_id, response = task["unique_id"], task["response"]
        expires_at = float(task["expires_at"])
        attempt = task.get("attempt", "")
        if not isinstance(attempt, str) or (attempt and not _JOB_ID.fullmatch(attempt)):
            raise ValueError("Invalid speech attempt")
        if not _JOB_ID.fullmatch(unique_id) or not isinstance(response, str):
            raise ValueError("Invalid pet audio job")
    except (ValueError, TypeError, KeyError, OverflowError):
        await _record_invalid_job(queue, raw)
        return

    key = f"{PET_TTS_KEY_PREFIX}:{unique_id}"
    if await queue.redis.exists(key):
        await queue.settle(raw)
        return
    status = "failed"
    if response.strip() and time.time() < expires_at:
        path = _pet_audio_directory() / f"pet_{unique_id}.wav"
        try:
            if not await asyncio.to_thread(_valid_wav, path):
                await asyncio.to_thread(_write_pet_wav, response, path)
            # A recovered WAV gets a full grace period after its new serving window.
            await asyncio.to_thread(os.utime, path, None)
            status = str(path)
        except Exception as e:
            metadata = failure_metadata(e, provider=TTS_PROVIDER, voice=TTS_VOICE)
            logger.error(
                "response_worker.pet_tts_failed unique_id=%s provider=%s voice=%s error=%s message=%s",
                unique_id,
                metadata["provider"],
                metadata["voice"],
                metadata["error_type"],
                str(e)[:200],
            )
            await publish_tts_error(
                queue.redis,
                provider=TTS_PROVIDER,
                voice=TTS_VOICE,
                error=e,
                source="pet_tts",
                extra={"unique_id": unique_id},
            )
            await publish_tts_error(
                queue.redis,
                provider=TTS_PROVIDER,
                voice=TTS_VOICE,
                error=e,
                source="pet_tts",
                key=pet_tts_error_key(unique_id),
                ttl=PET_TTS_ERROR_TTL_S,
                extra={"unique_id": unique_id},
            )
    published = await queue.redis.eval(
        _PUBLISH_SPEECH, 3, queue.inflight, key, f"pet_tts_requested:{unique_id}",
        raw, status, PET_TTS_TTL_S, attempt,
    )
    if published and status != "failed":
        logger.info("response_worker.pet_tts_ready unique_id=%s", unique_id)


async def pet_tts_task(_bot):
    queue = SpeechQueue(async_redis_client, PET_TTS_QUEUE, "pet_tts")
    readiness_task = start_tts_readiness(queue.redis, TTS_PROVIDER, TTS_VOICE)
    logger.info(
        "response_worker.pet_tts_queue_started queue=%s provider=%s voice=%s",
        queue.name,
        TTS_PROVIDER,
        TTS_VOICE,
    )
    next_sweep = 0.0
    try:
        while True:
            if time.monotonic() >= next_sweep:
                next_sweep = time.monotonic() + _PET_AUDIO_SWEEP_INTERVAL_S
                try:
                    await _sweep_pet_audio(queue.redis)
                except Exception:
                    logger.exception("response_worker.pet_tts_sweep_failed")
            try:
                raw, _ = await queue.receive()
                if raw is not None:
                    with request_id_context(raw_request_id(raw)):
                        await _serve_pet_tts(queue, raw)
            except Exception:
                logger.exception("response_worker.pet_tts_queue_error")
                await asyncio.sleep(1)
    finally:
        await stop_tts_readiness(readiness_task)


async def process_pet_check_queue(bot):
    await process_response_queue(PET_CHECK_QUEUE, DERF_RESPONSE_KEY, bot)


async def process_derf_response_queue(bot):
    await process_response_queue(DERF_RESPONSE_KEY_PREFIX, DERF_RESPONSE_KEY, bot)


async def process_nic_response_queue(bot):
    await process_response_queue(NIC_RESPONSE_KEY_PREFIX, NIC_RESPONSE_KEY, bot)
