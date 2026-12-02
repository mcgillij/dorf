import asyncio
import json
import logging
import os
import re
import tempfile
import time
from hashlib import sha256
from pathlib import Path
from stat import S_ISREG

from bot.constants import (
    DERF_RESPONSE_KEY,
    DERF_RESPONSE_KEY_PREFIX,
    NIC_RESPONSE_KEY,
    NIC_RESPONSE_KEY_PREFIX,
    TTS_VOICE,
    VOICE_RESPONSE_DEAD_QUEUE,
)
from bot.redis_client import async_redis_client
from bot.lms import query_with_tools
from bot.tools.intents import uses_tools
from bot.tools.pet_cards import CHECKS
from bot.tts import synthesize
from bot.workers.speech_queue import SpeechQueue

logger = logging.getLogger(__name__)

PET_RESPONSE_KEY_PREFIX = "pet_response"
PET_TTS_KEY_PREFIX = "pet_tts"
PET_TTS_QUEUE = "pet_tts_queue"
PET_TTS_TTL_S = 600
_PET_AUDIO_SWEEP_INTERVAL_S = 60
_PET_AUDIO_GRACE_S = 60
_RESPONSE_TTL_S = 3600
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
    try:
        task = json.loads(raw)
        unique_id = str(task["unique_id"]) if task["unique_id"] is not None else ""
        message = task["message"]
        if not _JOB_ID.fullmatch(unique_id) or not isinstance(message, str) or not message.strip():
            raise ValueError("Invalid response job")
    except (ValueError, TypeError, KeyError):
        await _record_invalid_job(queue, raw)
        return

    digest = sha256(f"{queue.name}\0{unique_id}".encode()).hexdigest()
    marker = f"text_response_published:{digest}"
    if await queue.redis.exists(marker):
        await queue.settle(raw)
        return

    mobile = task.get("source") == "android"
    context = task.get("context") if mobile else None
    check = CHECKS.get(message.strip().casefold()) if mobile and not context else None
    if mobile:
        await queue.redis.set(f"pet_stage:{unique_id}", check[0] if check else "working", ex=_RESPONSE_TTL_S)
    question = message
    if context:
        message = (
            f"Earlier question: {context['question']}\nEarlier reply: {context['answer']}\n"
            f"Follow-up question: {question}"
        )
    card = None
    try:
        if check:
            response, card = await check[1]()
        elif uses_tools(question):
            # Tool questions (service status, date/time) run through the LM
            # Studio tool path; on failure fall back to the normal chat LLM.
            try:
                response = await query_with_tools(message)
            except Exception:
                logger.exception(
                    "response_worker.tool_path_failed queue=%s unique_id=%s",
                    queue.name,
                    unique_id,
                )
                response = await bot.llm.get_response(message) or ""
        else:
            response = await bot.llm.get_response(message) or ""
        if not isinstance(response, str):
            raise TypeError("Expected model response text")
    except Exception:
        # A definite model failure returns immediately to the existing caller.
        logger.exception("response_worker.llm_failed queue=%s unique_id=%s", queue.name, unique_id)
        response = ""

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
        response = json.dumps(result)
        response_key_prefix = "pet_result"
    key = f"{response_key_prefix}:{unique_id}"
    await _publish_result(queue, raw, key, response, _RESPONSE_TTL_S, marker=marker, pet_audio=pet_audio)


async def process_response_queue(queue_name, response_key_prefix, bot):
    """Retain the request until its result and any pet audio job are published."""
    queue = SpeechQueue(async_redis_client, queue_name, "text_response")
    while True:
        try:
            raw, _ = await queue.receive()
            if raw is not None:
                await _answer_request(queue, raw, response_key_prefix, bot)
        except Exception:
            logger.exception("response_worker.loop_error queue=%s", queue_name)
            await asyncio.sleep(1)


def _write_pet_wav(response, path):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as scratch:
        pending_path = os.path.join(scratch, "speech.wav")
        synthesize(response, TTS_VOICE, pending_path)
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


async def _serve_pet_tts(queue, raw):
    try:
        task = json.loads(raw)
        unique_id, response = task["unique_id"], task["response"]
        expires_at = float(task["expires_at"])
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
            if not path.is_file():
                await asyncio.to_thread(_write_pet_wav, response, path)
            # A recovered WAV gets a full grace period after its new serving window.
            await asyncio.to_thread(os.utime, path, None)
            status = str(path)
        except Exception:
            logger.exception("response_worker.pet_tts_failed unique_id=%s", unique_id)
    await _publish_result(queue, raw, key, status, PET_TTS_TTL_S)
    if status != "failed":
        logger.info("response_worker.pet_tts_ready unique_id=%s", unique_id)


async def pet_tts_task(_bot):
    queue = SpeechQueue(async_redis_client, PET_TTS_QUEUE, "pet_tts")
    logger.info("response_worker.pet_tts_queue_started queue=%s", queue.name)
    next_sweep = 0.0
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
                await _serve_pet_tts(queue, raw)
        except Exception:
            logger.exception("response_worker.pet_tts_queue_error")
            await asyncio.sleep(1)


async def process_derf_response_queue(bot):
    await process_response_queue(DERF_RESPONSE_KEY_PREFIX, DERF_RESPONSE_KEY, bot)


async def process_nic_response_queue(bot):
    await process_response_queue(NIC_RESPONSE_KEY_PREFIX, NIC_RESPONSE_KEY, bot)
