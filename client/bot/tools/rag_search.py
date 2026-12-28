"""Public knowledge-base/RAG search model tool.

Uses the existing Chroma collection retrieval helper and returns bounded
context excerpts with source URLs. Empty collections and retrieval failures
degrade to short explanatory strings; private query/document text is not
logged.
"""

from __future__ import annotations

import logging

from bot import chroma
from bot.tools.links import record_tool_link
from bot.tools.media_utils import clean_text, clamp_int, run_coroutine_sync

logger = logging.getLogger(__name__)

_MAX_RESULTS = 5
_MAX_OUTPUT_CHARS = 1800
_MAX_CONTENT_CHARS = 420
_TIMEOUT_S = 10.0


def _bounded(text: str) -> str:
    if len(text) <= _MAX_OUTPUT_CHARS:
        return text
    return text[: _MAX_OUTPUT_CHARS - 1].rstrip() + "…"


async def _retrieve_async(query: str, limit: int):
    import asyncio

    return await asyncio.wait_for(
        asyncio.to_thread(chroma.query_chromadb, query, top_k=limit),
        timeout=_TIMEOUT_S,
    )


def knowledge_search(query: str, max_results: int = 5) -> str:
    """Search the local knowledge base for stored documents and return excerpts with sources.

    Use this for questions that may be covered by previously indexed web pages
    or documents. `max_results` is clamped to 1-5.
    """
    cleaned_query = clean_text(query, 300)
    if not cleaned_query:
        return "Knowledge search needs a non-empty query."
    limit = clamp_int(max_results, default=5, minimum=1, maximum=_MAX_RESULTS)
    try:
        matches = run_coroutine_sync(
            _retrieve_async(cleaned_query, limit), timeout_s=_TIMEOUT_S + 2.0
        )
    except TimeoutError:
        logger.warning("tool.knowledge_search_failed error=TimeoutError")
        return "Knowledge search timed out."
    except Exception as exc:
        logger.warning("tool.knowledge_search_failed error=%s", type(exc).__name__)
        return "Knowledge search failed right now."

    if not isinstance(matches, list) or not matches:
        return "No relevant knowledge base matches were found."

    lines = [f"Knowledge base results for: {cleaned_query}"]
    count = 0
    seen_urls: set[str] = set()
    for match in matches:
        if count >= limit:
            break
        if not isinstance(match, dict):
            continue
        url = str(match.get("url") or "").strip()
        if url and not url.lower().startswith(("http://", "https://")):
            url = ""
        if url and url.casefold() in seen_urls:
            continue
        if url:
            seen_urls.add(url.casefold())
            record_tool_link(url)
        title = clean_text(match.get("title") or "Untitled", 120)
        content = clean_text(match.get("content") or "", _MAX_CONTENT_CHARS)
        if not content:
            continue
        count += 1
        block = f"{count}. {title}"
        if url:
            block += f"\nURL: {url}"
        block += f"\n{content}"
        lines.append(block)

    if count == 0:
        return "No relevant knowledge base matches were found."
    lines.append("Use these sources when relevant and cite their URLs.")
    return _bounded("\n".join(lines))
