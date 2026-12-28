import lmstudio as lms
import asyncio
import contextvars
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore
from typing import List, Dict
import logging

from bot.tools.searxng_search import search_internet
from bot.tools.context import get_tool_context
from bot.tools.registry import (
    TOOL_OPTIONAL_SUFFIX,
    TOOL_QUERY_SUFFIX,
    resolve_tools,
)

from bot.config import LLM_MAX_CONCURRENCY, LLM_TIMEOUT_S
from bot.constants import MAX_PREDICTION_ROUNDS
from bot.chroma import RAGContextBuilder, collection
from bot.prompts import load_prompt

rag_builder = RAGContextBuilder(collection, search_internet, similarity_threshold=0.5)
logger = logging.getLogger(__name__)
Chat = lms.Chat


class LLMConfigError(RuntimeError):
    """Raised when the LM Studio model's prompt template is misconfigured (e.g. missing bosToken)."""


class LLMRequestError(Exception):
    """The LLM request failed (timeout/unreachable/error response)."""


_LLM_CALL_TIMEOUT_S = LLM_TIMEOUT_S
_ACT_CALL_TIMEOUT_S = 300

# Cancellation cannot stop synchronous SDK work. Keep its slot occupied
# until the real call exits and avoid flooding the default I/O executor.
_tool_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="model-tools")
_tool_slots = BoundedSemaphore(2)

# Chat responses are bounded separately from tool calls so a timed-out
# synchronous prediction cannot spawn an unbounded number of worker threads.
_chat_pool = ThreadPoolExecutor(
    max_workers=LLM_MAX_CONCURRENCY, thread_name_prefix="model-chat"
)


async def _run_tool_call(call):
    if not _tool_slots.acquire(blocking=False):
        raise RuntimeError("Model tool capacity exhausted")
    try:
        # ThreadPoolExecutor does not copy ContextVars, so capture the
        # caller's context explicitly. Tool functions read ToolContext from
        # this context inside model.act() on the worker thread.
        work = _tool_pool.submit(contextvars.copy_context().run, call)
    except BaseException:
        _tool_slots.release()
        raise
    work.add_done_callback(lambda _: _tool_slots.release())
    return await asyncio.wrap_future(work)


# The default (server-selected) model stays in `_model` for compatibility with
# existing callers/tests. Named per-persona models live in `_models` keyed by
# model name so each model handle is loaded once and reused.
_model = None
_models: dict[str | None, object] = {}
_model_lock = asyncio.Lock()


def _normalize_model_key(model_key: str | None) -> str | None:
    if model_key is None:
        return None
    if not isinstance(model_key, str):
        raise TypeError("model key must be a string or None")
    cleaned = model_key.strip()
    return cleaned or None


async def get_model(model_key: str | None = None):
    """Load an LM Studio model handle once per model name and reuse it."""
    global _model
    key = _normalize_model_key(model_key)
    if key is None:
        if _model is not None:
            return _model
        async with _model_lock:
            if _model is None:
                cached = _models.get(None)
                if cached is not None:
                    _model = cached
                else:
                    _model = await _run_tool_call(lms.llm)
                    _models[None] = _model
        return _model

    cached = _models.get(key)
    if cached is not None:
        return cached
    async with _model_lock:
        cached = _models.get(key)
        if cached is None:
            cached = await _run_tool_call(lambda: lms.llm(key))
            _models[key] = cached
    return cached


def clear_model_cache() -> None:
    """Drop cached model handles (test/admin reload helper)."""
    global _model, _model_lock
    _model = None
    _models.clear()
    _model_lock = asyncio.Lock()


async def respond_chat(
    chat: "lms.Chat",
    *,
    timeout: float | None = None,
    model_key: str | None = None,
    config: dict | None = None,
) -> str:
    """Send one chat to the configured LM Studio model off the event loop."""
    loop = asyncio.get_running_loop()
    effective_timeout = _LLM_CALL_TIMEOUT_S if timeout is None else timeout
    key = _normalize_model_key(model_key)

    async def _run():
        model = await (get_model(key) if key is not None else get_model())
        if config:
            return await loop.run_in_executor(
                _chat_pool, lambda: model.respond(chat, config=config)
            )
        return await loop.run_in_executor(_chat_pool, lambda: model.respond(chat))

    try:
        result = await asyncio.wait_for(_run(), timeout=effective_timeout)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error("model.failed stage=respond_chat error=%s", type(e).__name__)
        if isinstance(e, LLMConfigError):
            raise
        error_text = str(e)
        if "bosToken" in error_text or "ValidationError" in error_text:
            raise LLMConfigError(
                "Model configuration issue: the LM Studio model's prompt template is missing required fields. Please check your LM Studio model configuration."
            ) from e
        if isinstance(e, LLMRequestError):
            raise
        if isinstance(e, TimeoutError):
            raise LLMRequestError("timeout") from e
        raise LLMRequestError(type(e).__name__) from e

    if isinstance(result, str):
        return result
    content = extract_content(result)
    if content is None:
        return ""
    return content if isinstance(content, str) else str(content)


async def _respond_with_system_prompt(
    model,
    *,
    system_prompt: str,
    stage: str,
    query: str | None = None,
) -> str:
    """Shared system-prompt model call with timeout and config-error handling."""
    loop = asyncio.get_event_loop()
    chat = lms.Chat(system_prompt)
    if query is not None:
        chat.add_user_message(query)
    try:
        result = await asyncio.wait_for(
            loop.run_in_executor(
                None,
                lambda: model.respond(
                    chat,
                    on_message=chat.append,
                ),
            ),
            timeout=_LLM_CALL_TIMEOUT_S,
        )
        return result  # assuming this is text
    except Exception as e:
        logger.error("model.failed stage=%s error=%s", stage, type(e).__name__)
        if "bosToken" in str(e) or "ValidationError" in str(e):
            raise LLMConfigError(
                "Model configuration issue: the LM Studio model's prompt template is missing required fields. Please check your LM Studio model configuration."
            ) from e
        raise


async def _respond_with_prompt(
    model,
    *,
    prompt_name: str,
    stage: str,
    query: str | None = None,
) -> str:
    """Shared prompt-based model call with timeout and config-error handling."""
    return await _respond_with_system_prompt(
        model,
        system_prompt=load_prompt(prompt_name),
        stage=stage,
        query=query,
    )


async def wrap_model_to_indian_translate(
    model, query, on_message=None, callback=None
) -> str:
    """Translate English text to Indian Marathi using the tracked prompt."""
    return await _respond_with_prompt(
        model,
        prompt_name="translate_to_indian",
        stage="wrap_model_to_indian_translate",
        query=query,
    )


async def wrap_model_qa_insult(model) -> str:
    """Generate one QA insult using the tracked prompt."""
    return await _respond_with_prompt(
        model,
        prompt_name="qa_insult",
        stage="wrap_model_qa_insult",
    )


async def wrap_model_from_indian_translate(
    model, query, on_message=None, callback=None
) -> str:
    """Translate Indian Marathi text to English using the tracked prompt."""
    return await _respond_with_prompt(
        model,
        prompt_name="translate_from_indian",
        stage="wrap_model_from_indian_translate",
        query=query,
    )


async def wrap_model_translate_generic(
    model,
    query,
    *,
    target_language: str,
    source_language: str | None = None,
    on_message=None,
    callback=None,
) -> str:
    """Translate text to any shared-catalog language with a generic prompt."""
    from bot import language

    target_code = language.validate_language(target_language, allow_auto=False)
    target_label = language.language_label(target_code)
    direction = []
    if source_language:
        try:
            source_code = language.validate_language(source_language)
            source_label = language.language_label(source_code)
            direction.append(f"Source language: {source_label} ({source_code}).")
        except ValueError:
            pass
    direction.append(f"Target language: {target_label} ({target_code}).")
    system_prompt = (
        load_prompt("translate_generic") + "\n" + " ".join(direction)
    )
    return await _respond_with_system_prompt(
        model,
        system_prompt=system_prompt,
        stage="wrap_model_translate_generic",
        query=query,
    )


async def wrap_model(model, query, on_message=None, callback=None) -> str:
    """Summarize context for a query using the tracked prompt."""
    return await _respond_with_prompt(
        model,
        prompt_name="summarize_context",
        stage="wrap_model",
        query=query,
    )


async def wrap_model_act(model, query, tools, on_message=None, callback=None) -> str:
    """Wrap a synchronous call in an async context if necessary."""

    search_results = []

    try:
        await asyncio.wait_for(
            _run_tool_call(
                lambda: model.act(
                    query,
                    tools,
                    on_message=search_results.append,
                    max_prediction_rounds=MAX_PREDICTION_ROUNDS,
                ),
            ),
            timeout=_ACT_CALL_TIMEOUT_S,
        )
        logger.info("model.tools_completed messages=%d", len(search_results))
        return parse_all_texts(search_results)
    except Exception as e:
        logger.error("model.failed stage=wrap_model_act error=%s", type(e).__name__)
        if "bosToken" in str(e) or "ValidationError" in str(e):
            raise LLMConfigError(
                "Model configuration issue: the model's prompt template is missing required fields (bosToken). Please check your LM Studio model configuration."
            ) from e
        raise


async def qa_insult() -> str:
    """QA Insult"""
    model = await get_model()

    response = await wrap_model_qa_insult(
        model,
        # callback=callback,
    )
    content = extract_content(response)
    if not content:
        raise RuntimeError("qa_insult: empty model response")
    return content


async def translate_to_indian(query: str, callback=None) -> str:
    """translate"""
    model = await get_model()

    response = await wrap_model_to_indian_translate(
        model,
        query,
        # callback=callback,
    )
    content = extract_content(response)
    if not content:
        raise RuntimeError("translate: empty model response")
    return content


async def translate_to_english(query: str, callback=None) -> str:
    """translate"""
    model = await get_model()

    response = await wrap_model_from_indian_translate(
        model,
        query,
        # callback=callback,
    )
    content = extract_content(response)
    if not content:
        raise RuntimeError("translate: empty model response")
    return content


async def translate_generic(
    query: str, target_language: str, *, source_language: str | None = None
) -> str:
    """Translate text to a shared-catalog language, never logging the text."""
    model = await get_model()
    response = await wrap_model_translate_generic(
        model,
        query,
        target_language=target_language,
        source_language=source_language,
    )
    content = response if isinstance(response, str) else extract_content(response)
    if not content or not str(content).strip():
        raise RuntimeError("translate: empty model response")
    return str(content)


async def summarize(query: str, callback) -> str:
    """summarize"""
    model = await get_model()

    response = await wrap_model(
        model,
        query,
        # callback=callback,
    )
    content = extract_content(response)
    if not content:
        raise RuntimeError("summarize: empty model response")
    return content


async def search_with_tool(query: str, callback) -> str:
    """Searches using RAG + live search if needed."""

    def search_tool(query: str) -> List[Dict]:
        """Searches the internet for a given query"""
        return asyncio.run(search_internet(query, callback=callback))

    logger.info("model.search_started")

    model = await get_model()

    # Use RAG builder
    docs = await rag_builder.retrieve(query, callback=callback)
    context_text = rag_builder.build_context_text(docs)

    if context_text.strip():
        logger.info(f"Successfully built RAG context with {len(docs)} documents.")
        final_query = f"""Use the following knowledge to answer the query. Cite sources where relevant.

Context:
{context_text}

Query:
{query}
"""

        # Send it to the model
        response = await wrap_model(
            model,
            final_query,
            callback=callback,
        )
        content = extract_content(response)
        if not content:
            raise RuntimeError("search: empty model response")
        return content
    else:
        logger.info("No good RAG matches, falling back to live search.")

        final_query = (
            query
            + "Always use the 'search_tool' if you cannot answer from the provided Context. Give your response in text, never JSON"
        )

    tools = [search_tool]

    # Send it to the model
    response = await wrap_model_act(
        model,
        final_query,
        tools,
        callback=callback,
    )
    return response


async def query_with_tools(
    query: str,
    callback=None,
    *,
    allow_diagnostics: bool = False,
    optional: bool = False,
    source: str | None = None,
) -> str:
    """Run the model with policy-resolved tools.

    ``optional=True`` uses the softer prompt for model-driven tool selection
    (the model may answer directly); the default is the mandatory tool path
    used by regex-routed requests and diagnostics commands. Diagnostic tools
    require explicit ``allow_diagnostics`` authorization and a trusted source.
    """
    model = await get_model()
    if source is None:
        source = get_tool_context().source
    tools = resolve_tools(allow_diagnostics=allow_diagnostics, source=source)
    suffix = TOOL_OPTIONAL_SUFFIX if optional else TOOL_QUERY_SUFFIX
    logger.info("model.tools_started optional=%s tools=%d", bool(optional), len(tools))
    response = await wrap_model_act(
        model,
        query + suffix,
        tools,
        callback=callback,
    )
    return response


def parse_all_texts(search_results: list) -> str:
    """Return only the final assistant turn, excluding tool requests and results."""
    if search_results and search_results[-1].role == "assistant":
        parts = search_results[-1].content
        if not any(part.type == "toolCallRequest" for part in parts):
            text = "\n\n".join(
                part.text.strip() for part in parts if part.type == "text" and part.text.strip()
            )
            if text:
                return text
    raise RuntimeError("Tool model returned no final assistant text")


def extract_content(prediction_result):
    """
    Extract the content from an OpenAI PredictionResult object.

    Args:
        prediction_result: The PredictionResult object returned from OpenAI API

    Returns:
        str or None: The extracted content text, or None if nothing
        parseable is found. Callers must treat None as a failure, not
        as user-facing content.
    """
    # If it's already an object with content attribute
    if hasattr(prediction_result, "content"):
        return prediction_result.content

    # Alternative access methods if it's a dictionary-like structure
    elif isinstance(prediction_result, dict) and "content" in prediction_result:
        return prediction_result["content"]

    # If it's a more complex structure like OpenAI's completion response
    elif hasattr(prediction_result, "choices") and len(prediction_result.choices) > 0:
        # For OpenAI completions/chat completions
        if hasattr(prediction_result.choices[0], "message"):
            return prediction_result.choices[0].message.content
        elif hasattr(prediction_result.choices[0], "text"):
            return prediction_result.choices[0].text

    # If none of the above methods work
    return None
