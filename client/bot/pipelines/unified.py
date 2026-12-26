import asyncio
import logging
import time
import json
import re
from dataclasses import dataclass
from hashlib import sha256
from typing import Awaitable, Callable, Optional

from redis.exceptions import RedisError

from bot import memory
from bot.constants import LONG_RESPONSE_THRESHOLD, SUMMARIZER_RESPONSE_KEY
from bot.redis_client import redis_client
from bot.utilities import split_message, poll_redis_for_key_with_timeout
from bot.voice_jobs import SpeechRequest, TTSJob

logger = logging.getLogger(__name__)


SUMMARIZER_MAX_WAIT_S = 15.0
NIC_VOICE_MAX_CHARS = 180
NIC_VOICE_INSTRUCTION = (
    "Reply for a live voice conversation. Answer directly in one or two short sentences, "
    "using at most 25 words. Skip tangents and follow-up questions."
)
SENTENCE_END = re.compile(r"[.!?][\"'”’)]*(?=\s|$)")


SendCallable = Callable[[str], Awaitable[None]]


class EmptyModelResponse(RuntimeError):
    """The model returned no usable text for this turn."""


@dataclass(frozen=True)
class RequestContext:
    trace_id: str
    guild_id: Optional[int] = None
    channel_id: Optional[int] = None
    user_id: Optional[int] = None
    source: str = "unknown"  # voice|text|other
    persona: Optional[str] = None  # derf|nic|...
    speech: SpeechRequest | None = None


async def _redis_lpush(key: str, value: str) -> None:
    result = await asyncio.to_thread(redis_client.lpush, key, value)
    logger.debug("redis.lpush key=%s new_len=%s", key, result)


async def _redis_set(key: str, value: str) -> None:
    await asyncio.to_thread(redis_client.set, key, value)


async def send_text(send: SendCallable, text: str, *, max_len: int = 2000) -> None:
    for chunk in split_message(text or "", max_len):
        await send(chunk)


async def _send_response_stage(send, text, stage, *, identity, progress, save_progress):
    sent = f"{stage}_sent"
    count = f"{stage}_chunks_sent"
    if progress.get(sent):
        return
    offset = progress.get(count, 0)
    for index, chunk in enumerate(split_message(text, 2000)):
        if index < offset:
            continue
        if save_progress is None:
            await send(chunk)
        else:
            # Reuse the same Discord nonce if the send succeeded but its reply was lost.
            nonce = sha256(f"{identity}\0{stage}\0{index}".encode()).hexdigest()[:25]
            await send(chunk, nonce=nonce)
        progress[count] = index + 1
        if save_progress is not None:
            await save_progress()
    progress[sent] = True


async def summarize_if_needed(
    *,
    response_text: str,
    unique_id: str,
    summarizer_queue: str,
    ctx: RequestContext,
) -> str:
    if not response_text:
        return ""

    if len(response_text) <= LONG_RESPONSE_THRESHOLD:
        return response_text

    logger.info(
        "summarize.enqueue trace_id=%s unique_id=%s len=%s",
        ctx.trace_id,
        unique_id,
        len(response_text),
    )
    queued = time.time()
    deadline = queued + SUMMARIZER_MAX_WAIT_S
    summary_key = f"{SUMMARIZER_RESPONSE_KEY}:{unique_id}"
    try:
        async with asyncio.timeout(SUMMARIZER_MAX_WAIT_S):
            await _redis_lpush(
                summarizer_queue,
                json.dumps({
                    "unique_id": unique_id, "message": response_text,
                    "queued_at": queued, "deadline": deadline,
                }),
            )
            summary = await poll_redis_for_key_with_timeout(
                summary_key,
                max_wait_s=SUMMARIZER_MAX_WAIT_S,
                poll_interval_s=0.5,
                delete=True,
            )
    except (TimeoutError, RedisError):
        summary = None

    if summary is None:
        logger.error(
            "summarize.unavailable trace_id=%s unique_id=%s waited_s=%.3f fallback_chars=%d",
            ctx.trace_id,
            unique_id,
            time.time() - queued,
            len(response_text),
        )
        return response_text

    summary = (summary or "").strip()
    if not summary:
        logger.error(
            "summarize.empty trace_id=%s unique_id=%s summary_key=%s",
            ctx.trace_id,
            unique_id,
            summary_key,
        )
        return response_text

    return summary


async def enqueue_tts(
    *,
    audio_queue_name: str,
    unique_id: str,
    messages: list[str],
    speech: SpeechRequest,
) -> None:
    for index, msg in enumerate(messages, start=1):
        payload = TTSJob(unique_id, index, msg, speech).encode()
        logger.info(
            "tts.enqueue trace_id=%s unique_id=%s queue=%s index=%s text_len=%s payload_bytes=%s",
            speech.trace_id,
            unique_id,
            audio_queue_name,
            index,
            len(msg or ""),
            len(payload),
        )
        await _redis_lpush(audio_queue_name, payload)


def _spoken_response(text: str, speech: SpeechRequest) -> str:
    if speech.persona != "nic":
        return text
    text = " ".join(text.split())
    if len(text) <= NIC_VOICE_MAX_CHARS:
        return text

    end = max(
        (
            match.end()
            for match in SENTENCE_END.finditer(text, 0, NIC_VOICE_MAX_CHARS + 1)
            if match.end() <= NIC_VOICE_MAX_CHARS
        ),
        default=0,
    )
    if end:
        return text[:end]
    end = text.rfind(" ", 0, NIC_VOICE_MAX_CHARS + 1)
    return text[:end] if end > 0 else text[:NIC_VOICE_MAX_CHARS]


async def run_unified_response_pipeline(
    *,
    bot_instance,
    send: Callable[..., Awaitable[None]],
    prompt_text: str,
    unique_id: str,
    summarizer_queue_name: str,
    audio_queue_name: str,
    ctx: RequestContext,
    echo_prompt_to_chat: bool = True,
    progress: Optional[dict] = None,
    save_progress: Callable[[], Awaitable[None]] | None = None,
) -> str:
    """Unified pipeline:

    - (optional) echo prompt to chat
    - get LLM response
    - send response
    - optionally summarize and send
    - optionally enqueue TTS

    All Redis operations are pushed off the event loop via asyncio.to_thread.

    `save_progress` persists the mutable checkpoint between side effects.
    """

    progress = progress if progress is not None else {}
    nic_voice = ctx.source == "voice" and ctx.persona == "nic"
    started = time.time()
    logger.info(
        "pipeline.start source=%s persona=%s trace_id=%s unique_id=%s guild_id=%s channel_id=%s user_id=%s",
        ctx.source,
        ctx.persona,
        ctx.trace_id,
        unique_id,
        ctx.guild_id,
        ctx.channel_id,
        ctx.user_id,
    )

    # Older workers checkpointed blank replies and marked the empty chat
    # stage sent. Keep prompt delivery progress when regenerating the answer.
    cached = progress.get("llm_response")
    if "llm_response" in progress and (not isinstance(cached, str) or not cached.strip()):
        for key in (
            "llm_response", "chat_sent", "chat_chunks_sent", "final_for_voice",
            "summary_sent", "summary_chunks_sent", "tts_enqueued",
        ):
            progress.pop(key, None)

    delivery = dict(
        identity=f"{ctx.channel_id}\0{ctx.persona}\0{unique_id}",
        progress=progress,
        save_progress=save_progress,
    )
    if echo_prompt_to_chat:
        await _send_response_stage(send, prompt_text, "prompt", **delivery)

    if "llm_response" in progress:
        response_text = progress["llm_response"]
        logger.info(
            "pipeline.resume_llm trace_id=%s unique_id=%s len=%s",
            ctx.trace_id,
            unique_id,
            len(response_text),
        )
    else:
        llm_prompt = f"{NIC_VOICE_INSTRUCTION}\n\n{prompt_text}" if nic_voice else prompt_text
        scope = None
        if ctx.source == "voice":
            try:
                async with asyncio.timeout(5.0):
                    scope = await asyncio.to_thread(
                        memory.resolve_voice_scope,
                        ctx.persona,
                        ctx.guild_id,
                        ctx.channel_id,
                        ctx.user_id,
                    )
            except Exception as e:
                logger.error(
                    "pipeline.memory_resolve_failed trace_id=%s error=%s",
                    ctx.trace_id,
                    type(e).__name__,
                )
                scope = None
        if scope is not None:
            response_text = await bot_instance.llm.get_response(
                llm_prompt,
                conversation_id=scope.conversation_id,
                turn_id=unique_id,
                guild_id=ctx.guild_id,
                channel_id=ctx.channel_id,
                user_id=ctx.user_id,
                source="voice",
            )
        else:
            response_text = await bot_instance.llm.get_response(llm_prompt)
        if not isinstance(response_text, str) or not response_text.strip():
            raise EmptyModelResponse("No usable model reply")
        progress["llm_response"] = response_text
        if save_progress is not None:
            await save_progress()

    await _send_response_stage(send, response_text, "chat", **delivery)

    if nic_voice:
        final_for_voice = response_text
    elif "final_for_voice" in progress:
        final_for_voice = progress["final_for_voice"]
    else:
        final_for_voice = await summarize_if_needed(
            response_text=response_text,
            unique_id=unique_id,
            summarizer_queue=summarizer_queue_name,
            ctx=ctx,
        )
        progress["final_for_voice"] = final_for_voice
        if save_progress is not None:
            await save_progress()

    if final_for_voice != response_text:
        await _send_response_stage(send, final_for_voice, "summary", **delivery)

    if ctx.speech is not None:
        spoken = _spoken_response(final_for_voice or response_text, ctx.speech)
        if progress.get("tts_enqueued"):
            logger.info(
                "pipeline.resume_skip_tts trace_id=%s unique_id=%s", ctx.trace_id, unique_id
            )
        elif spoken and spoken.strip():
            await enqueue_tts(
                audio_queue_name=audio_queue_name,
                unique_id=unique_id,
                messages=[spoken],
                speech=ctx.speech,
            )
            progress["tts_enqueued"] = True
            if save_progress is not None:
                await save_progress()
        else:
            # An empty string used to reach kokoro and die there silently;
            # skip it explicitly.
            logger.info(
                "pipeline.skip_tts_empty trace_id=%s unique_id=%s",
                ctx.trace_id,
                unique_id,
            )

    logger.info(
        "pipeline.done trace_id=%s unique_id=%s response_len=%s elapsed_ms=%s",
        ctx.trace_id,
        unique_id,
        len(response_text),
        int((time.time() - started) * 1000),
    )

    return response_text


async def deliver_existing_response(
    *,
    send: SendCallable,
    response_text: str,
    unique_id: str,
    summarizer_queue_name: str,
    audio_queue_name: str,
    ctx: RequestContext,
) -> None:
    """Deliver a response that was computed elsewhere (e.g., via response worker).

    Keeps the same summarization + TTS behavior as the unified pipeline.
    """

    response_text = response_text or ""
    await send_text(send, response_text)

    final_for_voice = await summarize_if_needed(
        response_text=response_text,
        unique_id=unique_id,
        summarizer_queue=summarizer_queue_name,
        ctx=ctx,
    )
    if final_for_voice != response_text:
        await send_text(send, final_for_voice)

    if ctx.speech is not None:
        spoken = _spoken_response(final_for_voice or response_text, ctx.speech)
        if spoken and spoken.strip():
            await enqueue_tts(
                audio_queue_name=audio_queue_name,
                unique_id=unique_id,
                messages=[spoken],
                speech=ctx.speech,
            )
        else:
            logger.info(
                "pipeline.skip_tts_empty trace_id=%s unique_id=%s",
                ctx.trace_id,
                unique_id,
            )
