import re
import os
import uuid
from random import choice
import asyncio
import logging

from bot import history, lms
from bot.constants import FILTERED_KEYWORDS
from bot.lms import LLMRequestError
from bot.prompts import load_prompt
from bot.redis_client import redis_client

_RETRY_BACKOFF_S = 0.5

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
    replacements = mention_map.copy()
    replacements.update({mention[1:-1]: mention for mention in mention_map.values()})

    # Consume complete mentions as one token so their inner IDs stay untouched.
    return re.sub(
        r"\{\{user\d+\}\}|<@!?\d+>|(?<!\w)@\d+\b",
        lambda match: replacements.get(match[0], match[0]),
        response,
    )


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

    read = redis_client.getdel if delete else redis_client.get
    # Zero is the existing single-read mode. Positive budgets cover both the
    # Redis operation and the sleep, including a blocked executor.
    try:
        async with asyncio.timeout(max_wait_s if max_wait_s > 0 else 2):
            while True:
                response = await asyncio.to_thread(read, key)
                if response is not None:
                    return response.decode("utf-8") if isinstance(response, bytes) else response
                if max_wait_s <= 0:
                    return None
                await asyncio.sleep(poll_interval_s)
    except TimeoutError:
        return None


def split_message(message: str, max_length: int = 2000) -> list[str]:
    """Splits a message into chunks of a maximum length."""
    if message:
        return [message[i : i + max_length] for i in range(0, len(message), max_length)]
    else:
        return []


def _label_user_message(content: str, user_id: int | None) -> str:
    return history.label_user_content(content, user_id)


class LLMClient:
    def __init__(self, persona: str, *, prompt: str | None = None):
        if not isinstance(persona, str) or not persona.strip():
            raise ValueError("persona must be a non-empty string")
        self.persona = persona
        if prompt is None:
            self._system_prompt = load_prompt(persona)
        else:
            if not isinstance(prompt, str) or not prompt.strip():
                raise ValueError("prompt must be a non-empty string")
            self._system_prompt = prompt

    async def get_summarizer_response(self, message: str) -> str:
        try:
            chat = lms.Chat(load_prompt("summarizer"))
            chat.add_user_message(message)
            return await lms.respond_chat(chat)
        except Exception as e:
            logger.error("summarizer.failed error=%s", type(e).__name__)
            return ""

    async def get_response(
        self,
        message: str,
        *,
        conversation_id: str | None = None,
        turn_id: str | None = None,
        guild_id: int | None = None,
        channel_id: int | None = None,
        user_id: int | None = None,
        author_name: str | None = None,
        source: str = "text",
    ) -> str:
        """Ask the LM Studio model for a response.

        Retries once, then raises LLMRequestError so callers can requeue/dead-
        letter the request instead of speaking an error message aloud.
        """
        use_history = bool(conversation_id)
        if use_history and turn_id:
            try:
                recorded = await asyncio.to_thread(
                    history.get_recorded_response,
                    conversation_id,
                    turn_id,
                    persona=self.persona,
                )
            except Exception as e:
                logger.error("llm.history_load_failed error=%s", type(e).__name__)
                recorded = None
            if recorded:
                return recorded

        chat = lms.Chat(self._system_prompt)

        if use_history:
            try:
                prior = await asyncio.to_thread(
                    history.load_history,
                    conversation_id,
                    user_labels=True,
                    exclude_turn_id=turn_id,
                )
            except Exception as e:
                logger.error("llm.history_load_failed error=%s", type(e).__name__)
                prior = []
            for item in prior:
                if item.role == "user":
                    chat.add_user_message(_label_user_message(item.content, item.user_id))
                elif item.role == "assistant":
                    chat.add_assistant_response(item.content)

        chat.add_user_message(_label_user_message(message, user_id))

        attempts = 2
        last_error: LLMRequestError | None = None
        response = ""
        for attempt in range(1, attempts + 1):
            try:
                raw = await lms.respond_chat(chat)
                if not isinstance(raw, str) or not raw.strip():
                    raise LLMRequestError("empty response")
                response = raw
                break
            except lms.LLMConfigError:
                raise
            except LLMRequestError as e:
                last_error = e
                logger.error("llm.request_failed attempt=%s error=%s", attempt, type(e).__name__)
                if attempt < attempts:
                    await asyncio.sleep(_RETRY_BACKOFF_S)
        else:
            raise last_error or LLMRequestError("unknown error")

        if use_history:
            try:
                await asyncio.to_thread(
                    history.record_exchange,
                    conversation_id,
                    self.persona,
                    message,
                    response,
                    guild_id=guild_id,
                    channel_id=channel_id,
                    user_id=user_id,
                    author_name=author_name,
                    turn_id=turn_id,
                    source=source,
                )
            except Exception as e:
                logger.error("llm.history_save_failed error=%s", type(e).__name__)

        return response
