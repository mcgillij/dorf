import asyncio
import json
import time
import logging
from bot.constants import (
    DERF_SUMMARIZER_QUEUE,
    NIC_SUMMARIZER_QUEUE,
    SUMMARIZER_RESPONSE_KEY,
)
from bot.log_context import raw_request_id, request_id_context
from bot.redis_client import async_redis_client, redis_client

logger = logging.getLogger(__name__)


async def _summarize(task, bot):
    now = time.time()
    remaining = min(15, float(task.get("deadline", now + 15)) - now)
    age = max(0, now - float(task.get("queued_at", now)))
    if remaining <= 0:
        logger.info("summarizer.expired wait_s=%.3f", age)
        return None
    try:
        async with asyncio.timeout(remaining):
            response = await bot.llm.get_summarizer_response(task["message"])
    except TimeoutError:
        logger.info("summarizer.timeout wait_s=%.3f", age)
        return None
    logger.info("summarizer.finished wait_s=%.3f useful=%s", age, bool((response or "").strip()))
    return (response or "").strip()


async def process_queue(queue_name, response_key_prefix, bot):
    """
    Generic function to process requests from a Redis queue.
    """
    while True:
        try:
            result = await async_redis_client.brpop(queue_name, timeout=30)
            if result is None:
                continue
            _, task_data = result
            with request_id_context(raw_request_id(task_data)):
                logger.info(f"{queue_name} item found, processing")
                # Parse task data
                task = json.loads(task_data)
                unique_id = task["unique_id"]
                message = task["message"]

                response = await _summarize(task, bot)
                if response is None:
                    continue
                if not response:
                    logger.error(
                        "summarizer.empty queue=%s unique_id=%s message_len=%s",
                        queue_name,
                        unique_id,
                        len(message or ""),
                    )

                # Store the response in Redis for retrieval. TTL guards against
                # leaks when the waiter gave up (15s poll) before deleting the key.
                await asyncio.to_thread(
                    redis_client.set,
                    f"{response_key_prefix}:{unique_id}",
                    response,
                    ex=3600,
                )
        except Exception as e:
            logger.error("summarizer.failed queue=%s error=%s", queue_name, type(e).__name__)
            await asyncio.sleep(1)


async def process_derf_summarizer_queue(bot):
    """
    Wrapper for processing the summarizer queue using derf_bot.
    """
    await process_queue(DERF_SUMMARIZER_QUEUE, SUMMARIZER_RESPONSE_KEY, bot)


async def process_nic_summarizer_queue(bot):
    """
    Wrapper for processing the nic_summarizer queue using nicole_bot.
    """
    await process_queue(NIC_SUMMARIZER_QUEUE, SUMMARIZER_RESPONSE_KEY, bot)
