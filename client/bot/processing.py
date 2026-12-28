import json
import logging
import asyncio
import os
import time
from hashlib import sha256

import discord

from bot.utilities import (
    generate_unique_id,
    poll_redis_for_key_with_timeout,
    preprocess_mentions,
    postprocess_mentions,
)
from bot import language, server_config, voice_ops
from bot.redis_client import redis_client
from bot.config import CHAT_CHANNEL_ID, discord_diagnostics_allowed
from bot.pipelines.unified import RequestContext, deliver_existing_response
from bot.voice_jobs import SpeechRequest
from bot.constants import (
    DERF_SUMMARIZER_QUEUE,
    NIC_SUMMARIZER_QUEUE,
    DERF_RESPONSE_KEY_PREFIX,
    NIC_RESPONSE_KEY_PREFIX,
    DERF_RESPONSE_KEY,
    NIC_RESPONSE_KEY,
    DERF_AUDIO_QUEUE,
    NIC_AUDIO_QUEUE,
    CLIENT_RESPONSE_WAIT_MAX_S,
    MENTION_MAP_KEY_PREFIX,
    QUEUE_LIMIT,
    QUEUE_LIMITS,
    RESPONSE_TTL_S,
)

logger = logging.getLogger(__name__)

# How long a text command waits for the response worker before giving up.
RESPONSE_WAIT_MAX_S = float(os.getenv("RESPONSE_WAIT_MAX_S", str(CLIENT_RESPONSE_WAIT_MAX_S)))
_QUEUE_LIMIT = QUEUE_LIMIT
_ENQUEUE_RESPONSE = f"""
if redis.call('LLEN', KEYS[1]) >= tonumber(ARGV[1]) then return 0 end
redis.call('SET', KEYS[2], ARGV[2], 'EX', {RESPONSE_TTL_S})
redis.call('LPUSH', KEYS[1], ARGV[3])
return 1
"""


# Generalized function to queue message processing
async def queue_message_processing(ctx, message: str, queue_name: str):
    unique_id = generate_unique_id(ctx, message)
    logger.info(f"{queue_name.capitalize()}: Unique ID: {unique_id}")
    # Preprocess mentions
    message, mention_map = await preprocess_mentions(ctx, message)
    # Include the author so a channel follow-up cannot recall a different
    # member's history. DMs are separate even when no guild is available.
    guild = getattr(getattr(ctx, "guild", None), "id", None)
    channel = getattr(getattr(ctx, "channel", None), "id", None)
    scope = f"{queue_name}:{guild}:{channel}:{ctx.author.id}"
    session = sha256(scope.encode()).hexdigest() if channel else None
    mention_map_key = f"{MENTION_MAP_KEY_PREFIX}:{unique_id}"
    queued = time.time()
    queue_limit = QUEUE_LIMITS.get(queue_name, _QUEUE_LIMIT)
    admitted = await asyncio.to_thread(
        redis_client.eval, _ENQUEUE_RESPONSE, 2, queue_name, mention_map_key,
        queue_limit, json.dumps(mention_map),
        json.dumps({
            "unique_id": unique_id,
            "message": message,
            "queued_at": queued,
            "deadline": queued + RESPONSE_WAIT_MAX_S,
            "discord_session": session,
            "discord_author_id": ctx.author.id,
            "allow_diagnostics": discord_diagnostics_allowed(ctx.author.id),
            "discord_guild_id": guild,
            "discord_channel_id": channel,
            "discord_author_name": (
                getattr(ctx.author, "display_name", None)
                or getattr(ctx.author, "name", None)
            ),
        }),
    )
    return unique_id if admitted else None


# Wrappers for specific queues
async def queue_derf_message_processing(ctx, message: str):
    return await queue_message_processing(ctx, message, DERF_RESPONSE_KEY_PREFIX)


async def queue_nic_message_processing(ctx, message: str):
    return await queue_message_processing(ctx, message, NIC_RESPONSE_KEY_PREFIX)


# Generalized function to process and send responses
async def process_response(
    ctx,
    unique_id: str,
    response_key_prefix: str,
    summarizer_queue: str,
    started_at_us: int,
):
    # Poll Redis for the result (bounded: a dead response worker must not hang
    # the command forever).
    key = f"{response_key_prefix}:{unique_id}"
    response = await poll_redis_for_key_with_timeout(
        key, max_wait_s=RESPONSE_WAIT_MAX_S, delete=True
    )
    if response is None:
        logger.error(
            "%s: no response after %.0fs (response worker down?); key=%s",
            response_key_prefix,
            RESPONSE_WAIT_MAX_S,
            key,
        )
        await ctx.send("Something went wrong getting a response — try again in a bit.")
        return
    if not response.strip():
        logger.warning(
            "%s: LLM returned an empty response; key=%s", response_key_prefix, key
        )
        await ctx.send("I couldn't come up with a response — try again in a bit.")
        return
    # Postprocess mentions
    mention_map_key = f"{MENTION_MAP_KEY_PREFIX}:{unique_id}"
    mention_map_raw = await asyncio.to_thread(redis_client.get, mention_map_key)
    if mention_map_raw:
        mention_map = json.loads(mention_map_raw)
        response = await postprocess_mentions(ctx, response, mention_map)
    session = ctx.bot.voice_session
    speech = None
    effective_chat_channel = server_config.get_chat_channel_id(
        getattr(ctx.guild, "id", None), fallback=CHAT_CHANNEL_ID
    )
    if (
        isinstance(ctx.channel, discord.TextChannel)
        and ctx.channel.id == effective_chat_channel
        and getattr(ctx.guild, "id", None) == session.room.guild_id
        and voice_ops.get_relay_enabled()
        and not voice_ops.get_muted()
        and not voice_ops.is_user_relay_suppressed(getattr(ctx.author, "id", None))
        and session.can_relay_text(session.room, ctx.channel.id)
    ):
        detected_language = language.detect_language(response)
        speech_language = (
            detected_language
            if language.base_language(detected_language) != "en"
            else None
        )
        speech = SpeechRequest(
            session.room,
            ctx.bot.persona,
            str(unique_id),
            started_at_us,
            text_channel_id=ctx.channel.id,
            language=speech_language,
        )
    await deliver_existing_response(
        send=ctx.send,
        response_text=response,
        unique_id=str(unique_id),
        summarizer_queue_name=summarizer_queue,
        audio_queue_name=(
            DERF_AUDIO_QUEUE
            if response_key_prefix == DERF_RESPONSE_KEY
            else NIC_AUDIO_QUEUE
        ),
        ctx=RequestContext(
            trace_id=str(unique_id),
            guild_id=getattr(ctx.guild, "id", None),
            channel_id=getattr(ctx.channel, "id", None),
            user_id=getattr(ctx.author, "id", None),
            source="text",
            persona="derf" if response_key_prefix == DERF_RESPONSE_KEY else "nic",
            speech=speech,
        ),
    )


# Wrappers for specific response processing
async def process_derf_response(ctx, unique_id: str, started_at_us: int):
    await process_response(
        ctx,
        unique_id,
        DERF_RESPONSE_KEY,
        DERF_SUMMARIZER_QUEUE,
        started_at_us,
    )


async def process_nic_response(ctx, unique_id: str, started_at_us: int):
    await process_response(
        ctx,
        unique_id,
        NIC_RESPONSE_KEY,
        NIC_SUMMARIZER_QUEUE,
        started_at_us,
    )
