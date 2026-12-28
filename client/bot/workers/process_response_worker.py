import asyncio
import inspect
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

from bot import history, language as language_module, memory, preferences, server_config
from bot.log_context import raw_request_id, request_id_context
from bot.config import discord_diagnostics_allowed
from bot.constants import (
    ANDROID_RESPONSE_QUEUE,
    DERF_RESPONSE_KEY,
    MEDIA_MAX_BYTES,
    MEDIA_MAX_DIMENSION,
    MEDIA_MAX_REQUEST_ATTACHMENTS,
    MEDIA_MIME_TYPES,
    DERF_RESPONSE_KEY_PREFIX,
    DESKTOP_RESPONSE_QUEUE,
    NIC_RESPONSE_KEY,
    NIC_RESPONSE_KEY_PREFIX,
    PET_CHECK_QUEUE,
    PET_RESPONSE_KEY_PREFIX,
    PET_RESULT_KEY_PREFIX,
    PET_STAGE_KEY_PREFIX,
    PET_TTS_KEY_PREFIX,
    PET_TTS_QUEUE,
    PET_TTS_TTL_S,
    REQUEST_CANCEL_KEY_PREFIX,
    REQUEST_CANCEL_TTL_S,
    REQUEST_STAGE_KEY_PREFIX,
    REQUEST_STAGE_TTL_S,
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
from bot.tools.media import collect_tool_media, normalize_tool_media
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
from bot.request_events import publish_request_event
from bot.workers.speech_queue import SpeechQueue

logger = logging.getLogger(__name__)

_PET_AUDIO_SWEEP_INTERVAL_S = 60
_PET_AUDIO_GRACE_S = 60
_RESPONSE_TTL_S = RESPONSE_TTL_S
_WORKER_READY_TTL_S = WORKER_READY_TTL_S
_REQUEST_STAGE_TTL_S = REQUEST_STAGE_TTL_S
_REQUEST_CANCEL_TTL_S = REQUEST_CANCEL_TTL_S
_CLEAR_READINESS = """
if redis.call('GET', KEYS[1]) == ARGV[1] then redis.call('DEL', KEYS[1]) end
"""
_JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_PUBLISH_RESULT = f"""
if not redis.call('LPOS', KEYS[1], ARGV[1]) then return 0 end
local ok, task = pcall(cjson.decode, ARGV[1])
if ok and type(task) == 'table' and task.unique_id then
    if redis.call('EXISTS', '{REQUEST_CANCEL_KEY_PREFIX}:' .. tostring(task.unique_id)) == 1 then
        redis.call('LREM', KEYS[1], -1, ARGV[1])
        return 0
    end
end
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


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


async def _record_worker_metric(kind, name, *, outcome, duration_ms, source=None, user_id=None, channel_id=None, guild_id=None, error_type=None):
    try:
        from bot import metrics as metrics_store

        await metrics_store.record_event_async(
            kind,
            name,
            outcome=outcome,
            duration_ms=duration_ms,
            user_id=user_id,
            channel_id=channel_id,
            guild_id=guild_id,
            source=source,
            error_type=error_type,
        )
    except Exception:
        logger.debug("response_worker.metric_failed kind=%s name=%s", kind, name)


def _validate_attachments(value) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MEDIA_MAX_REQUEST_ATTACHMENTS:
        raise ValueError("Invalid attachments")
    attachments: list[dict] = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Invalid attachments")
        media_id = item.get("media_id") or item.get("attachment_id")
        attachment_id = item.get("attachment_id") or item.get("media_id")
        if (
            not isinstance(media_id, str)
            or not isinstance(attachment_id, str)
            or media_id != attachment_id
            or not _JOB_ID.fullmatch(media_id)
        ):
            raise ValueError("Invalid attachments")
        if item.get("kind") != "image" or item.get("mime") not in MEDIA_MIME_TYPES:
            raise ValueError("Invalid attachments")
        byte_count = item.get("bytes")
        width = item.get("width")
        height = item.get("height")
        if (
            type(byte_count) is not int
            or not (0 < byte_count <= MEDIA_MAX_BYTES)
            or type(width) is not int
            or type(height) is not int
            or not (0 < width <= MEDIA_MAX_DIMENSION)
            or not (0 < height <= MEDIA_MAX_DIMENSION)
        ):
            raise ValueError("Invalid attachments")
        descriptor = {
            "attachment_id": attachment_id,
            "media_id": media_id,
            "kind": "image",
            "mime": item["mime"],
            "bytes": byte_count,
            "width": width,
            "height": height,
        }
        name = item.get("name")
        if name is not None:
            if not isinstance(name, str) or len(name) > 128:
                raise ValueError("Invalid attachments")
            cleaned_name = "".join(
                ch for ch in name if ord(ch) >= 32 and ord(ch) != 127
            ).strip()
            if cleaned_name:
                descriptor["name"] = cleaned_name
        expires_at = item.get("expires_at")
        if expires_at is not None:
            if (
                not isinstance(expires_at, (int, float))
                or isinstance(expires_at, bool)
                or expires_at <= 0
            ):
                raise ValueError("Invalid attachments")
            descriptor["expires_at"] = int(expires_at)
        attachments.append(descriptor)
    return attachments


def _attachment_notes(attachments: list[dict]) -> str:
    if not attachments:
        return ""
    lines = [
        "Attached images (metadata only; pixel/vision inspection is not available, "
        "so do not claim to have seen image pixels):"
    ]
    for index, item in enumerate(attachments, start=1):
        name = item.get("name") or f"image.{str(item.get('mime', 'image/png')).split('/')[-1]}"
        lines.append(
            f"{index}. image {name} ({item['mime']}, {item['width']}x{item['height']}, "
            f"{item['bytes']} bytes)"
        )
    return "\n".join(lines)[:1200]


def _decode_stage(value) -> dict:
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    if not isinstance(value, str) or not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


async def _read_request_stage(redis, unique_id: str) -> dict:
    getter = getattr(redis, "get", None)
    if getter is None:
        return {}
    try:
        value = await _maybe_await(getter(f"{REQUEST_STAGE_KEY_PREFIX}:{unique_id}"))
    except Exception:
        return {}
    return _decode_stage(value)


async def _write_request_stage(redis, unique_id: str, stage: dict) -> bool:
    setter = getattr(redis, "set", None)
    if setter is None:
        return False
    try:
        await _maybe_await(
            setter(
                f"{REQUEST_STAGE_KEY_PREFIX}:{unique_id}",
                json.dumps(stage),
                ex=REQUEST_STAGE_TTL_S,
            )
        )
        return True
    except Exception:
        logger.warning(
            "response_worker.stage_write_failed unique_id=%s", unique_id, exc_info=True
        )
        return False


async def _record_stage(
    redis,
    unique_id: str,
    *,
    stage: str | None = None,
    source: str | None = None,
    queue: str | None = None,
    queued_at: float | None = None,
    started_at: float | None = None,
    finished_at: float | None = None,
    cancelled: bool | None = None,
    cancel_reason: str | None = None,
    error: str | None = None,
    tts_status: str | None = None,
    language: dict | None = None,
    effective_language: str | None = None,
    tts_language: dict | None = None,
    card: dict | None = None,
    create: bool = False,
    allow_terminal: bool = False,
) -> bool:
    existing = await _read_request_stage(redis, unique_id)
    if not existing:
        if not create:
            return False
        existing = {}
    existing_stage = existing.get("stage")
    previous_tts = existing.get("tts_status") or existing.get("tts_stage")
    previous_cancelled = existing.get("cancelled") is True
    already_cancelled = existing.get("cancelled") is True or existing_stage == "cancelled"
    if already_cancelled and not allow_terminal:
        if stage is not None and stage != "cancelled":
            return False
        if tts_status is not None and tts_status != "tts_cancelled":
            return False
    if existing_stage in ("ready", "failed") and not allow_terminal:
        if stage is not None and stage != existing_stage:
            return False
    now = time.time()
    existing.setdefault("request_id", unique_id)
    if stage is not None:
        existing["stage"] = stage
        if stage != "queued":
            existing.pop("queue_position", None)
            existing.pop("queue_depth", None)
    if source is not None:
        existing["source"] = source
        existing["client"] = source
    elif existing.get("source") is not None and existing.get("client") is None:
        existing["client"] = existing["source"]
    if queue is not None:
        existing["queue"] = queue
    if queued_at is not None and existing.get("queued_at") is None:
        existing["queued_at"] = queued_at
    if started_at is not None and existing.get("started_at") is None:
        existing["started_at"] = started_at
    if finished_at is not None:
        existing["finished_at"] = finished_at
    if cancelled is not None:
        existing["cancelled"] = bool(cancelled)
    if cancel_reason is not None:
        existing["cancel_reason"] = cancel_reason
    if error is not None:
        existing["error"] = error
    elif stage == "ready":
        existing.pop("error", None)
    if tts_status is not None:
        existing["tts_status"] = tts_status
        existing["tts_stage"] = tts_status
        existing["tts_updated_at"] = now
    if language is not None:
        existing["language"] = language
    if effective_language is not None:
        existing["effective_language"] = effective_language
    if tts_language is not None:
        current_language = existing.get("language")
        if not isinstance(current_language, dict):
            current_language = {}
        else:
            current_language = dict(current_language)
        current_language["tts"] = tts_language
        existing["language"] = current_language
    if card is not None:
        existing["card"] = card
    existing["updated_at"] = now
    written = await _write_request_stage(redis, unique_id, existing)
    changed = (
        stage is not None and stage != existing_stage
    ) or (
        tts_status is not None and tts_status != previous_tts
    ) or (
        cancelled is not None and bool(cancelled) != bool(previous_cancelled)
    )
    if written and changed:
        fields = {
            key: existing.get(key)
            for key in (
                "stage", "source", "client", "queue", "queue_position",
                "queue_depth", "queued_at", "started_at", "updated_at",
                "finished_at", "cancelled", "cancel_reason", "error",
                "tts_status", "tts_stage", "tts_updated_at",
            )
            if key in existing
        }
        await publish_request_event(redis, unique_id, "stage", **fields)
    return written


async def _cancel_requested(redis, unique_id: str) -> bool:
    exists = getattr(redis, "exists", None)
    if exists is None:
        return False
    return bool(await _maybe_await(exists(f"{REQUEST_CANCEL_KEY_PREFIX}:{unique_id}")))


async def _clear_cancel_marker(redis, unique_id: str) -> None:
    deleter = getattr(redis, "delete", None)
    if deleter is None:
        return
    try:
        await _maybe_await(deleter(f"{REQUEST_CANCEL_KEY_PREFIX}:{unique_id}"))
    except Exception:
        logger.warning(
            "response_worker.cancel_marker_cleanup_failed unique_id=%s",
            unique_id,
            exc_info=True,
        )


async def _settle_cancelled(queue, raw: str, unique_id: str, source: str | None, *, tts: bool = False) -> None:
    try:
        await queue.settle(raw)
    except Exception:
        logger.warning(
            "response_worker.cancel_settle_failed unique_id=%s", unique_id, exc_info=True
        )
    if tts:
        await _record_stage(
            queue.redis, unique_id, tts_status="tts_cancelled", create=False
        )
    else:
        await publish_request_event(
            queue.redis,
            unique_id,
            "error",
            code="cancelled",
            message="Request cancelled",
        )
        await _record_stage(
            queue.redis,
            unique_id,
            stage="cancelled",
            source=source,
            cancelled=True,
            cancel_reason="client_cancelled",
            finished_at=time.time(),
            create=True,
            allow_terminal=True,
        )
    await _clear_cancel_marker(queue.redis, unique_id)


async def _record_invalid_job(queue, raw):
    record = {"raw": raw, "queue": queue.name, "stage": queue.stage, "dead_reason": "invalid_job"}
    await queue.settle(raw, VOICE_RESPONSE_DEAD_QUEUE, json.dumps(record), limit=200)
    logger.warning("response_worker.invalid_job queue=%s", queue.name)


async def _publish_result(queue, raw, key, value, ttl, *, marker=None, pet_audio=None):
    keys = [queue.inflight, key, marker or key]
    if pet_audio is not None:
        keys.append(PET_TTS_QUEUE)
    return await queue.redis.eval(
        _PUBLISH_RESULT, len(keys), *keys, raw, value, ttl, pet_audio or ""
    )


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
        context = task.get("context")
        # Mirror the submission limits before advancing the stage. An invalid
        # claim left in flight would be picked up ahead of every subsequent job.
        if context is not None and (
            not isinstance(context, dict) or not all(
                isinstance(context.get(key), str)
                and bool(context[key].strip())
                and len(context[key]) <= limit
                for key, limit in (("question", 1000), ("answer", 4000))
            )
        ):
            raise ValueError("Invalid follow-up context")
        attachments = _validate_attachments(task.get("attachments"))
        requested_language = task.get("language")
        if requested_language is not None:
            requested_language = language_module.validate_language(requested_language)
        if "speech" in task and not isinstance(task.get("speech"), bool):
            raise ValueError("Invalid speech preference")
    except (ValueError, TypeError, KeyError, OverflowError):
        if mobile_id:
            # Retrying a failed settlement must never overwrite a saved answer.
            await queue.redis.set(
                f"{PET_RESULT_KEY_PREFIX}:{mobile_id}",
                json.dumps({"response": "", "speech_on_demand": True}),
                nx=True, ex=_RESPONSE_TTL_S,
            )
            await _record_stage(
                queue.redis, mobile_id, stage="failed", error="invalid_job", create=False
            )
            await publish_request_event(
                queue.redis, mobile_id, "error", code="invalid_job",
                message="Invalid request payload",
            )
            await _record_worker_metric(
                "pet", "request", outcome="failure", duration_ms=0.0,
                source="android", error_type="InvalidJob",
            )
        await _record_invalid_job(queue, raw)
        return

    digest = sha256(f"{queue.name}\0{unique_id}".encode()).hexdigest()
    marker = f"text_response_published:{digest}"
    if await queue.redis.exists(marker):
        await queue.settle(raw)
        return

    started = time.time()
    execution_mono = time.monotonic()
    source = task.get("source")
    pet_source = source in ("godot", "android")
    metric_kwargs = {
        "source": source or "text",
        "user_id": task.get("discord_author_id"),
        "channel_id": task.get("discord_channel_id"),
        "guild_id": task.get("discord_guild_id"),
    }

    async def record_pet(outcome, error_type=None):
        if pet_source:
            await _record_worker_metric(
                "pet",
                "request",
                outcome=outcome,
                duration_ms=(time.monotonic() - execution_mono) * 1000,
                error_type=error_type,
                **metric_kwargs,
            )

    if await _cancel_requested(queue.redis, unique_id):
        logger.info(
            "response_worker.cancelled queue=%s unique_id=%s stage=before_start",
            queue.name, unique_id,
        )
        await record_pet("cancelled", "Cancelled")
        await _settle_cancelled(queue, raw, unique_id, source)
        return

    persona = getattr(bot, "persona", None) or (
        "nic" if response_key_prefix == NIC_RESPONSE_KEY else "derf"
    )
    # Only the trusted Discord/API producers set this flag. Older jobs and
    # requests from the unauthenticated desktop mode get public tools only.
    allow_diagnostics = task.get("allow_diagnostics") is True
    if "source" not in task:
        allow_diagnostics = allow_diagnostics and discord_diagnostics_allowed(task.get("discord_author_id"))
    check = (
        CHECKS.get(message.strip().casefold())
        if pet_source and allow_diagnostics and not context
        else None
    )
    start_stage = check[0] if check else "working"
    if pet_source:
        await _record_stage(
            queue.redis,
            unique_id,
            stage=start_stage,
            source=source,
            queue=queue.name,
            queued_at=queued_at,
            started_at=started,
            create=True,
        )
        if mobile:
            await queue.redis.set(
                f"{PET_STAGE_KEY_PREFIX}:{unique_id}", start_stage, ex=REQUEST_STAGE_TTL_S
            )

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

    user_language = getattr(user_preferences, "language", None) if user_preferences else None
    guild_language = None
    if task.get("discord_guild_id") is not None:
        try:
            guild_timeout = max(0.1, min(2.0, deadline - time.time()))
            async with asyncio.timeout(guild_timeout):
                guild_language = await asyncio.to_thread(
                    server_config.get_guild_language, task.get("discord_guild_id")
                )
        except Exception as e:
            logger.warning(
                "response_worker.guild_language_failed queue=%s unique_id=%s error=%s",
                queue.name,
                unique_id,
                type(e).__name__,
            )
    language_plan = language_module.plan_language(
        message,
        requested=requested_language,
        user_preference=user_language,
        guild_default=guild_language,
    )
    language_meta = language_plan.metadata()
    speech_language = language_module.speech_language_for_plan(language_plan)
    language_meta["speech_language"] = speech_language
    if pet_source:
        await _record_stage(
            queue.redis,
            unique_id,
            language=language_meta,
            effective_language=language_plan.target_language,
            create=False,
        )

    question = message
    if context and not has_prior:
        message = (
            f"Earlier question: {context['question']}\nEarlier reply: {context['answer']}\n"
            f"Follow-up question: {question}"
        )
    attachment_notes = _attachment_notes(attachments)
    if attachment_notes:
        message = f"{message}\n\n{attachment_notes}"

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
    if await _cancel_requested(queue.redis, unique_id):
        logger.info(
            "response_worker.cancelled queue=%s unique_id=%s stage=before_model",
            queue.name, unique_id,
        )
        await record_pet("cancelled", "Cancelled")
        await _settle_cancelled(queue, raw, unique_id, source)
        return
    if pet_source and check is None:
        await _record_stage(queue.redis, unique_id, stage="generating", create=False)
    llm_started = time.monotonic()
    llm_outcome = "success"
    llm_error = None
    try:
        if remaining <= 0:
            raise TimeoutError
        # One budget includes queue wait, tools, fallback, retries and backoff.
        with collect_tool_links() as collected_tool_links, collect_tool_media() as collected_tool_media:
            async with asyncio.timeout(remaining):
                with use_tool_context(tool_context):
                    response, card = await answer()
        if not isinstance(response, str) or not response.strip():
            llm_outcome = "failure"
            llm_error = "EmptyResponse"
            raise ValueError("Expected nonempty model response text")
    except Exception as e:
        llm_outcome = "failure"
        llm_error = type(e).__name__
        logger.error(
            "response_worker.llm_failed queue=%s unique_id=%s error=%s",
            queue.name, unique_id, type(e).__name__,
        )
        response, card = "", None
    finally:
        if check is None:
            await _record_worker_metric(
                "llm",
                "chat",
                outcome=llm_outcome,
                duration_ms=(time.monotonic() - llm_started) * 1000,
                error_type=llm_error,
                **metric_kwargs,
            )
    answer_ok = isinstance(response, str) and bool(response.strip())
    if answer_ok and check is None:
        response, translation_meta = await language_module.translate_for_plan(
            response, language_plan
        )
        language_meta["translation"] = translation_meta
    else:
        language_meta["translation"] = {
            "status": "not_needed",
            "target_language": language_plan.target_language,
        }
    if pet_source:
        await _record_stage(
            queue.redis,
            unique_id,
            language=language_meta,
            effective_language=language_plan.target_language,
            create=False,
        )
    logger.info(
        "response_worker.finished queue=%s unique_id=%s wait_s=%.3f execution_s=%.3f",
        queue.name, unique_id, max(0, started - queued_at), time.time() - started,
    )

    if await _cancel_requested(queue.redis, unique_id):
        logger.info(
            "response_worker.cancelled queue=%s unique_id=%s stage=before_publish",
            queue.name, unique_id,
        )
        await record_pet("cancelled", "Cancelled")
        await _settle_cancelled(queue, raw, unique_id, source)
        return

    final_text = response if isinstance(response, str) else ""
    pet_audio = None
    if task.get("source") == "godot":
        response_key_prefix = PET_RESPONSE_KEY_PREFIX
    if task.get("source") == "godot" and task.get("speech") is not False:
        pet_audio_payload = {
            "unique_id": unique_id,
            "response": response,
            "expires_at": time.time() + PET_TTS_TTL_S,
        }
        if speech_language is not None:
            pet_audio_payload["language"] = speech_language
        pet_audio = json.dumps(pet_audio_payload)
    if mobile:
        result = {"response": response, "speech_on_demand": True}
        if card is not None:
            result["card"] = card
        if speech_language is not None:
            result["language"] = speech_language
        links = extract_links(response, collected_tool_links)
        if links:
            result["links"] = links
        media = normalize_tool_media(collected_tool_media)
        if media:
            result["media"] = media
        response = json.dumps(result)
        response_key_prefix = "pet_result"
    key = f"{response_key_prefix}:{unique_id}"
    published = await _publish_result(queue, raw, key, response, _RESPONSE_TTL_S, marker=marker, pet_audio=pet_audio)
    if isinstance(published, int) and published == 0:
        if await _cancel_requested(queue.redis, unique_id):
            logger.info(
                "response_worker.cancelled queue=%s unique_id=%s stage=publish_rejected",
                queue.name, unique_id,
            )
            await record_pet("cancelled", "Cancelled")
            await _settle_cancelled(queue, raw, unique_id, source)
            return
    if pet_source:
        if answer_ok:
            await publish_request_event(
                queue.redis, unique_id, "text_delta",
                text=final_text, index=0, final=True,
            )
            await publish_request_event(
                queue.redis, unique_id, "text_final", text=final_text,
            )
        else:
            await publish_request_event(
                queue.redis, unique_id, "error",
                code="empty_response",
                message="The reply could not be generated.",
            )
        await _record_stage(
            queue.redis,
            unique_id,
            stage="ready" if answer_ok else "failed",
            finished_at=time.time(),
            error=None if answer_ok else "empty_response",
            language=language_meta,
            effective_language=language_plan.target_language,
            card=card,
            create=False,
        )
        if pet_audio is not None:
            await _record_stage(queue.redis, unique_id, tts_status="tts_queued", create=False)
        await record_pet(
            "success" if answer_ok else "failure",
            None if answer_ok else "EmptyResponse",
        )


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


def _write_pet_wav(response, path, *, voice=TTS_VOICE, lang=None):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as scratch:
        pending_path = os.path.join(scratch, "speech.wav")
        if lang:
            synthesize(response, voice, pending_path, lang=lang)
        else:
            synthesize(response, voice, pending_path)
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
_PUBLISH_SPEECH = f"""
if not redis.call('LPOS', KEYS[1], ARGV[1]) then return 0 end
local ok, task = pcall(cjson.decode, ARGV[1])
if ok and type(task) == 'table' and task.unique_id then
    if redis.call('EXISTS', '{REQUEST_CANCEL_KEY_PREFIX}:' .. tostring(task.unique_id)) == 1 then
        redis.call('LREM', KEYS[1], -1, ARGV[1])
        return 0
    end
end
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
        speech_language = task.get("language")
        if speech_language is not None:
            if not isinstance(speech_language, str):
                raise ValueError("Invalid pet audio language")
            try:
                speech_language = language_module.validate_language(speech_language)
            except ValueError:
                speech_language = None
            if speech_language == language_module.AUTO_LANGUAGE:
                speech_language = None
    except (ValueError, TypeError, KeyError, OverflowError):
        await _record_invalid_job(queue, raw)
        return

    if await _cancel_requested(queue.redis, unique_id):
        logger.info("response_worker.pet_tts_cancelled unique_id=%s stage=before_start", unique_id)
        await _settle_cancelled(queue, raw, unique_id, None, tts=True)
        return

    if speech_language is None:
        stage_data = await _read_request_stage(queue.redis, unique_id)
        language_meta = stage_data.get("language") if isinstance(stage_data, dict) else None
        if isinstance(language_meta, dict):
            candidate = language_meta.get("speech_language")
            if candidate is None and language_meta.get("resolved") == "auto":
                target = language_meta.get("target_language")
                if isinstance(target, str) and language_module.base_language(target) != "en":
                    candidate = target
            if isinstance(candidate, str) and candidate.strip():
                try:
                    speech_language = language_module.validate_language(candidate)
                except ValueError:
                    speech_language = None
                if speech_language == language_module.AUTO_LANGUAGE:
                    speech_language = None
    key = f"{PET_TTS_KEY_PREFIX}:{unique_id}"
    if await queue.redis.exists(key):
        await queue.settle(raw)
        return
    status = "failed"
    tts_started = time.monotonic()
    tts_error = None
    if response.strip() and time.time() < expires_at:
        if await _cancel_requested(queue.redis, unique_id):
            logger.info("response_worker.pet_tts_cancelled unique_id=%s stage=before_synthesis", unique_id)
            await _settle_cancelled(queue, raw, unique_id, None, tts=True)
            return
        await _record_stage(queue.redis, unique_id, tts_status="tts_generating", create=False)
        path = _pet_audio_directory() / f"pet_{unique_id}.wav"
        tts_plan = await asyncio.to_thread(
            language_module.plan_tts_language,
            TTS_PROVIDER,
            TTS_VOICE,
            speech_language,
        )
        if tts_plan.fallback_reason:
            logger.info(
                "response_worker.pet_tts_language_fallback unique_id=%s language=%s reason=%s",
                unique_id,
                tts_plan.language or "auto",
                tts_plan.fallback_reason,
            )
        await _record_stage(
            queue.redis,
            unique_id,
            tts_language=tts_plan.metadata(),
            create=False,
        )
        try:
            if not await asyncio.to_thread(_valid_wav, path):
                await asyncio.to_thread(
                    _write_pet_wav,
                    response,
                    path,
                    voice=tts_plan.voice,
                    lang=tts_plan.lang,
                )
            # A recovered WAV gets a full grace period after its new serving window.
            await asyncio.to_thread(os.utime, path, None)
            status = str(path)
        except Exception as e:
            metadata = failure_metadata(
                e, provider=TTS_PROVIDER, voice=tts_plan.voice
            )
            tts_error = metadata["error_type"]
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
                voice=tts_plan.voice,
                error=e,
                source="pet_tts",
                extra={"unique_id": unique_id},
            )
            await publish_tts_error(
                queue.redis,
                provider=TTS_PROVIDER,
                voice=tts_plan.voice,
                error=e,
                source="pet_tts",
                key=pet_tts_error_key(unique_id),
                ttl=PET_TTS_ERROR_TTL_S,
                extra={"unique_id": unique_id},
            )
    if await _cancel_requested(queue.redis, unique_id):
        logger.info("response_worker.pet_tts_cancelled unique_id=%s stage=before_publish", unique_id)
        await _settle_cancelled(queue, raw, unique_id, None, tts=True)
        return
    published = await queue.redis.eval(
        _PUBLISH_SPEECH, 3, queue.inflight, key, f"pet_tts_requested:{unique_id}",
        raw, status, PET_TTS_TTL_S, attempt,
    )
    if not published and await _cancel_requested(queue.redis, unique_id):
        logger.info("response_worker.pet_tts_cancelled unique_id=%s stage=publish_rejected", unique_id)
        await _settle_cancelled(queue, raw, unique_id, None, tts=True)
        return
    if published:
        if status == "failed":
            await publish_request_event(
                queue.redis, unique_id, "error",
                code="tts_failed",
                message="Speech synthesis failed",
            )
        else:
            await publish_request_event(
                queue.redis, unique_id, "tts_ready",
                status="tts_ready",
                url=f"/api/tts/{unique_id}",
                provider=TTS_PROVIDER,
            )
        await _record_stage(
            queue.redis,
            unique_id,
            tts_status="tts_failed" if status == "failed" else "tts_ready",
            create=False,
        )
        await _record_worker_metric(
            "pet",
            "tts",
            outcome="failure" if status == "failed" else "success",
            duration_ms=(time.monotonic() - tts_started) * 1000,
            source="godot",
            error_type=tts_error,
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


async def process_android_response_queue(bot):
    await process_response_queue(ANDROID_RESPONSE_QUEUE, DERF_RESPONSE_KEY, bot)


async def process_desktop_response_queue(bot):
    await process_response_queue(DESKTOP_RESPONSE_QUEUE, DERF_RESPONSE_KEY, bot)


async def process_nic_response_queue(bot):
    await process_response_queue(NIC_RESPONSE_KEY_PREFIX, NIC_RESPONSE_KEY, bot)
