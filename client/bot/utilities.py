import re
import os
import uuid
from random import randint, choice
import aiohttp
import asyncio
import logging
import time

from bot.redis_client import redis_client
from bot.config import LLM_HOST
from bot.constants import FILTERED_KEYWORDS

timeout = aiohttp.ClientTimeout(total=int(os.getenv("LLM_TIMEOUT_S", "60")))


class LLMRequestError(Exception):
    """The LLM backend failed after retries (timeout/unreachable/error status)."""


logger = logging.getLogger(__name__)


def get_random_image_path(directory):
    """
    Returns a random image file path from the specified directory.

    Args:
        directory (str): The path to the directory containing images.

    Returns:
        str: The full path to a randomly selected image file, or None if no images are found.
    """
    try:
        image_files = [
            entry.name
            for entry in os.scandir(directory)
            if entry.is_file()
            and entry.name.lower().endswith((".png", ".jpg", ".jpeg", ".gif"))
        ]  # Filter for common image extensions

        if not image_files:
            logger.info(
                f"No images found in directory: {directory}"
            )  # helpful debug message
            return None

        random_image = choice(image_files)
        return os.path.join(directory, random_image)  # Construct the full path
    except FileNotFoundError:
        logger.info(f"Directory not found: {directory}")
        return None
    except Exception as e:
        logger.info(f"An error occurred: {e}")  # Catch other potential errors
        return None


async def preprocess_mentions(ctx, message: str) -> tuple[str, dict]:
    """
    Replace Discord mentions with placeholders and return the mapping.
    Returns: (processed_message, mention_map)
    """

    mention_map = {}
    placeholder_counter = 1

    def replace_mention(match):
        nonlocal placeholder_counter
        user_id = match.group(1)
        placeholder = f"{{{{user{placeholder_counter}}}}}"  # e.g., {{user1}}

        # Store original mention
        mention_map[placeholder] = f"<@{user_id}>"

        placeholder_counter += 1
        return placeholder

    # Regex for user mentions (supports <@user_id> and <@!user_id>)
    processed_message = re.sub(r"<@!?(\d+)>", replace_mention, message)
    return processed_message, mention_map


async def postprocess_mentions(ctx, response: str, mention_map: dict) -> str:
    """
    Replace placeholders in LLM response with original mentions.
    Also handle any @IDs that match the mapped users.
    """
    # First, replace placeholders
    for placeholder, mention in mention_map.items():
        response = response.replace(placeholder, mention)

    # Then, replace any @IDs that are in the map

    def replace_id(match):
        user_id = match.group(1)
        mention = f"<@{user_id}>"
        # Check if this ID is in our map (as value)
        for m in mention_map.values():
            if m == mention:
                return mention
        return match.group(0)  # Leave as is if not in map

    response = re.sub(r"@(\d+)", replace_id, response)
    return response


def filter_message(message: str) -> bool:
    return any(keyword.lower() in message.lower() for keyword in FILTERED_KEYWORDS)


def generate_unique_id(ctx, message: str) -> str:
    """Generates a unique ID for a text-command request.

    Previously this was an md5 of context+message, which collided whenever the
    same user sent the same message twice; identical IDs then shared the same
    response key and mention map. uuid4 has no such collision.
    """
    return uuid.uuid4().hex


async def poll_redis_for_key_with_timeout(
    key: str,
    *,
    poll_interval_s: float = 0.5,
    max_wait_s: float = 15.0,
    delete: bool = True,
) -> str | None:
    """Poll Redis for `key` for up to `max_wait_s` seconds.

    Returns:
        - The decoded value (including empty string) if the key is found.
        - None if the deadline elapses.
    """

    deadline = time.monotonic() + max_wait_s
    read = redis_client.getdel if delete else redis_client.get
    while True:
        response = await asyncio.to_thread(read, key)
        if response is not None:
            return response.decode("utf-8") if isinstance(response, bytes) else response

        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(poll_interval_s)


def split_message(message: str, max_length: int = 2000) -> list[str]:
    """Splits a message into chunks of a maximum length."""
    if message:
        return [message[i : i + max_length] for i in range(0, len(message), max_length)]
    else:
        return []


class LLMClient:
    def __init__(self, auth_token: str, workspace: str, session_id: str):
        self.auth_token = auth_token
        self.workspace = workspace
        self.session_id = session_id

    async def get_summarizer_response(self, message: str) -> str:
        url = f"http://{LLM_HOST}/api/v1/workspace/summarizer/chat"
        headers = {
            "accept": "application/json",
            "Authorization": f"Bearer {self.auth_token}",
            "Content-Type": "application/json",
        }
        data = {
            "message": message,
            "mode": "chat",
            "sessionId": randint(0, 1000000),
            "attachments": [],
        }
        async with aiohttp.ClientSession(timeout=timeout) as session:
            try:
                async with session.post(url, headers=headers, json=data) as response:
                    if response.status == 200:
                        json_response = await response.json()
                        return json_response.get("textResponse", "")
                    else:
                        logger.error(
                            f"Error: {response.status} - {await response.text()}"
                        )
                        return ""
            except asyncio.TimeoutError:
                logger.error("Summarizer request timed out.")
                return ""
            except Exception as e:
                logger.error(f"Exception during summarizer API call: {e}")
                return ""

    async def get_response(self, message: str) -> str:
        """Ask the LLM workspace for a response.

        Retries once, then raises LLMRequestError so callers can requeue/dead-
        letter the request instead of speaking an error message aloud.
        """
        url = f"http://{LLM_HOST}/api/v1/workspace/{self.workspace}/chat"
        headers = {
            "accept": "application/json",
            "Authorization": f"Bearer {self.auth_token}",
            "Content-Type": "application/json",
        }
        data = {
            "message": message,
            "mode": "chat",
            "sessionId": self.session_id,
            "attachments": [],
        }

        attempts = 2
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.post(
                        url, headers=headers, json=data
                    ) as response:
                        if response.status == 200:
                            json_response = await response.json()
                            return json_response.get("textResponse", "") or ""
                        body = await response.text()
                        logger.error(
                            "llm.error attempt=%s status=%s body=%s",
                            attempt,
                            response.status,
                            (body[:500] + "…") if len(body) > 500 else body,
                        )
                        last_error = LLMRequestError(f"status {response.status}")
            except asyncio.TimeoutError:
                logger.error("llm.timeout attempt=%s", attempt)
                last_error = LLMRequestError("timeout")
            except LLMRequestError:
                raise
            except Exception as e:
                logger.error("llm.exception attempt=%s error=%s", attempt, e)
                last_error = LLMRequestError(str(e))

            if attempt < attempts:
                await asyncio.sleep(1.0)

        raise last_error or LLMRequestError("unknown error")
