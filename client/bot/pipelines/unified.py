import asyncio
import logging
import time
import json
import re
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Awaitable, Callable, Optional

from redis.exceptions import RedisError

from bot import language, memory, personas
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
PHRASE_END = re.compile(r"[,;:](?=\s)|[—–](?=\s)")

# Spoken chunks aim for 120-240 characters. Tiny fragments are joined up to the
# hard cap so short sentences do not turn into many one-word TTS requests.
SPEECH_CHUNK_MIN_CHARS = 80
SPEECH_CHUNK_TARGET_CHARS = 200
SPEECH_CHUNK_MAX_CHARS = 240
SPEECH_CHUNK_HARD_MAX_CHARS = 300

_ABBREVIATIONS = frozenset({
    "mr", "mrs", "ms", "mx", "dr", "prof", "sr", "jr", "st", "vs", "etc",
    "e.g", "i.e", "a.m", "p.m", "u.s", "u.k", "no", "fig", "approx", "dept",
    "inc", "ltd", "co", "mt", "ft", "ave", "blvd", "gen", "gov", "sgt",
    "capt", "lt", "col", "maj", "rev", "hon", "pres", "supt",
})
_DOTTED_ABBREVIATION = re.compile(r"(?:[a-z]\.)+[a-z]", re.IGNORECASE)
_TOKEN_STRIP_CHARS = "(\"'“‘[<{"
_TOKEN_TRAILING_CHARS = ".,;:!?)\"'”’]}>"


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
    language: Optional[str] = None
    user_language: Optional[str] = None
    guild_language: Optional[str] = None


def _speech_for_plan(
    speech: SpeechRequest | None, plan: language.LanguagePlan
) -> SpeechRequest | None:
    if speech is None:
        return None
    value = language.speech_language_for_plan(plan)
    if speech.language == value:
        return speech
    return replace(speech, language=value)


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
    progress: Optional[dict] = None,
    save_progress: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Enqueue ordered TTS chunks.

    ``progress["tts_enqueued_chunks"]`` lets a resumed pipeline continue after
    a partially enqueued response without duplicating earlier chunks.
    """
    pending = [msg for msg in messages if isinstance(msg, str) and msg.strip()]
    started = 0
    if progress is not None:
        recorded = progress.get("tts_enqueued_chunks")
        if type(recorded) is int and recorded > 0:
            started = recorded

    for index, msg in enumerate(pending, start=1):
        if index <= started:
            continue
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
        if progress is not None:
            progress["tts_enqueued_chunks"] = index
            if save_progress is not None:
                await save_progress()


def _is_false_sentence_end(text: str, period_index: int) -> bool:
    """Return True for abbreviation/URL/email periods that end a token, not a sentence."""
    token_start = text.rfind(" ", 0, period_index) + 1
    token_end = text.find(" ", period_index)
    if token_end == -1:
        token_end = len(text)
    token_with_period = text[token_start:token_end]
    if "://" in token_with_period or "@" in token_with_period:
        return True
    if token_with_period.lower().startswith("www."):
        return True

    word = text[token_start:period_index].lstrip(_TOKEN_STRIP_CHARS).rstrip(_TOKEN_TRAILING_CHARS)
    if not word:
        return False
    lowered = word.casefold()
    if lowered in _ABBREVIATIONS:
        return True
    if _DOTTED_ABBREVIATION.fullmatch(lowered):
        return True
    # Initials such as "J. Smith" or acronyms such as "U.S.".
    if len(word) == 1 and word.isupper() and word != "I":
        return True
    return False


def _split_sentences(text: str) -> list[str]:
    pieces: list[str] = []
    start = 0
    for match in SENTENCE_END.finditer(text):
        if text[match.start()] == "." and _is_false_sentence_end(text, match.start()):
            continue
        piece = text[start:match.end()].strip()
        if piece:
            pieces.append(piece)
        start = match.end()
    tail = text[start:].strip()
    if tail:
        pieces.append(tail)
    return pieces


def _split_phrases(text: str) -> list[str]:
    pieces: list[str] = []
    start = 0
    for match in PHRASE_END.finditer(text):
        piece = text[start:match.end()].strip()
        if piece:
            pieces.append(piece)
        start = match.end()
    tail = text[start:].strip()
    if tail:
        pieces.append(tail)
    return pieces or [text]


def _split_by_words(text: str, *, target: int, hard_max: int) -> list[str]:
    chunks: list[str] = []
    current = ""
    for word in text.split():
        if len(word) > hard_max:
            if current:
                chunks.append(current)
                current = ""
            while len(word) > hard_max:
                chunks.append(word[:hard_max])
                word = word[hard_max:]
            current = word
            continue
        if not current:
            current = word
        elif len(current) + 1 + len(word) <= target:
            current = f"{current} {word}"
        else:
            chunks.append(current)
            current = word
    if current:
        chunks.append(current)
    return chunks


def split_speech_chunks(
    text: str,
    *,
    max_chars: int = SPEECH_CHUNK_HARD_MAX_CHARS,
) -> list[str]:
    """Split spoken text into ordered sentence/phrase chunks without dropping content."""
    if not isinstance(text, str):
        return []
    normalized = " ".join(text.split())
    if not normalized:
        return []
    if max_chars < 1:
        max_chars = 1
    hard_max = max_chars
    target = min(SPEECH_CHUNK_TARGET_CHARS, hard_max)
    soft_max = min(SPEECH_CHUNK_MAX_CHARS, hard_max)
    min_chars = min(SPEECH_CHUNK_MIN_CHARS, hard_max)

    segments: list[str] = []
    for sentence in _split_sentences(normalized):
        if len(sentence) <= soft_max:
            segments.append(sentence)
            continue
        for phrase in _split_phrases(sentence):
            if len(phrase) <= soft_max:
                segments.append(phrase)
            else:
                segments.extend(_split_by_words(phrase, target=target, hard_max=hard_max))

    chunks: list[str] = []
    current = ""
    for segment in segments:
        segment = segment.strip()
        if not segment:
            continue
        if not current:
            current = segment
            continue
        candidate = f"{current} {segment}"
        if len(candidate) <= soft_max or (
            len(current) < min_chars and len(candidate) <= hard_max
        ):
            current = candidate
        else:
            chunks.append(current)
            current = segment
    if current:
        if chunks and len(current) < min_chars:
            candidate = f"{chunks[-1]} {current}"
            if len(candidate) <= hard_max:
                chunks[-1] = candidate
                current = ""
        if current:
            chunks.append(current)
    return chunks


# Readable alias for callers/tests that describe the output as spoken chunks.
split_spoken_chunks = split_speech_chunks


def _truncate_spoken(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    end = max(
        (
            match.end()
            for match in SENTENCE_END.finditer(text, 0, limit + 1)
            if match.end() <= limit
        ),
        default=0,
    )
    if end:
        return text[:end].rstrip()
    end = text.rfind(" ", 0, limit + 1)
    return text[:end].rstrip() if end > 0 else text[:limit]


def _persona_spoken_limit(persona: str | None) -> int | None:
    if not persona:
        return None
    try:
        limit = personas.get_persona(persona).max_spoken_chars
    except Exception:
        return None
    return limit if type(limit) is int and limit > 0 else None


def _spoken_response(text: str, speech: SpeechRequest) -> str:
    if not isinstance(text, str):
        return ""
    if speech.persona == "nic":
        text = " ".join(text.split())
        text = _truncate_spoken(text, NIC_VOICE_MAX_CHARS)

    limit = _persona_spoken_limit(speech.persona)
    if limit is not None and len(text) > limit:
        text = _truncate_spoken(" ".join(text.split()), limit)
    return text


async def _enqueue_spoken(
    *,
    audio_queue_name: str,
    unique_id: str,
    text: str,
    speech: SpeechRequest,
    progress: Optional[dict] = None,
    save_progress: Callable[[], Awaitable[None]] | None = None,
) -> bool:
    chunks = split_speech_chunks(_spoken_response(text, speech))
    if not chunks:
        return False
    await enqueue_tts(
        audio_queue_name=audio_queue_name,
        unique_id=unique_id,
        messages=chunks,
        speech=speech,
        progress=progress,
        save_progress=save_progress,
    )
    return True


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
            "tts_enqueued_chunks", "language",
        ):
            progress.pop(key, None)

    language_plan = language.plan_language(
        prompt_text,
        requested=ctx.language,
        user_preference=ctx.user_language,
        guild_default=ctx.guild_language,
    )
    speech = _speech_for_plan(ctx.speech, language_plan)

    delivery = dict(
        identity=f"{ctx.channel_id}\0{ctx.persona}\0{unique_id}",
        progress=progress,
        save_progress=save_progress,
    )
    if echo_prompt_to_chat:
        await _send_response_stage(send, prompt_text, "prompt", **delivery)

    if "llm_response" in progress:
        response_text = progress["llm_response"]
        language_metadata = progress.get("language")
        if not isinstance(language_metadata, dict):
            language_metadata = {
                **language_plan.metadata(),
                "translation": "not_needed",
            }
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
        response_text, translation_metadata = await language.translate_for_plan(
            response_text, language_plan
        )
        language_metadata = {
            **language_plan.metadata(),
            "translation": translation_metadata,
        }
        progress["language"] = language_metadata
        progress["llm_response"] = response_text
        if save_progress is not None:
            await save_progress()

    logger.info(
        "pipeline.language trace_id=%s unique_id=%s effective=%s target=%s translation=%s",
        ctx.trace_id,
        unique_id,
        language_metadata.get("resolved", language_plan.effective),
        language_metadata.get("target_language", language_plan.target_language),
        (language_metadata.get("translation") or {}).get("status")
        if isinstance(language_metadata.get("translation"), dict)
        else language_metadata.get("translation"),
    )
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

    if speech is not None:
        if progress.get("tts_enqueued"):
            logger.info(
                "pipeline.resume_skip_tts trace_id=%s unique_id=%s", ctx.trace_id, unique_id
            )
        elif await _enqueue_spoken(
            audio_queue_name=audio_queue_name,
            unique_id=unique_id,
            text=final_for_voice or response_text,
            speech=speech,
            progress=progress,
            save_progress=save_progress,
        ):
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
        plan = language.plan_language(
            response_text,
            requested=ctx.language,
            user_preference=ctx.user_language,
            guild_default=ctx.guild_language,
        )
        speech = _speech_for_plan(ctx.speech, plan)
        enqueued = await _enqueue_spoken(
            audio_queue_name=audio_queue_name,
            unique_id=unique_id,
            text=final_for_voice or response_text,
            speech=speech,
        )
        if not enqueued:
            logger.info(
                "pipeline.skip_tts_empty trace_id=%s unique_id=%s",
                ctx.trace_id,
                unique_id,
            )
