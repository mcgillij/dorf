import json
import logging
import asyncio
import os
import time
from hashlib import sha256

from bot.utilities import (
    generate_unique_id,
    poll_redis_for_key_with_timeout,
    preprocess_mentions,
    postprocess_mentions,
)
from bot.redis_client import redis_client
from bot.config import discord_diagnostics_allowed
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
)

logger = logging.getLogger(__name__)

# How long a text command waits for the response worker before giving up.
RESPONSE_WAIT_MAX_S = float(os.getenv("RESPONSE_WAIT_MAX_S", "120"))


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
    # Store mention map in Redis
    mention_map_key = f"mention_map:{unique_id}"
    await asyncio.to_thread(
        redis_client.set, mention_map_key, json.dumps(mention_map), ex=3600
    )  # 1 hour TTL
    queued = time.time()
    await asyncio.to_thread(
        redis_client.lpush,
        queue_name,
        json.dumps({
            "unique_id": unique_id,
            "message": message,
            "queued_at": queued,
            "deadline": queued + RESPONSE_WAIT_MAX_S,
            "discord_session": session,
            "allow_diagnostics": discord_diagnostics_allowed(ctx.author.id),
        }),
    )
    return unique_id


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
    mention_map_key = f"mention_map:{unique_id}"
    mention_map_raw = await asyncio.to_thread(redis_client.get, mention_map_key)
    if mention_map_raw:
        mention_map = json.loads(mention_map_raw)
        response = await postprocess_mentions(ctx, response, mention_map)
    session = ctx.bot.voice_session
    speech = None
    # The text channel stays in RequestContext. Speech uses the configured room.
    if getattr(ctx.guild, "id", None) == session.room.guild_id and session.has_listeners(session.room):
        speech = SpeechRequest(session.room, ctx.bot.persona, str(unique_id), started_at_us)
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
