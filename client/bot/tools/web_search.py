"""Public web search model tool.

Runs the existing bounded SearXNG search helper synchronously on the model
tool thread, formats a short list of title/URL/snippet results for the model,
and records source links for response metadata. Query text, snippets and
errors are never written to logs.
"""

from __future__ import annotations

import logging
import os

from bot.tools.links import record_tool_link
from bot.tools.media_utils import (
    clamp_int,
    clean_text,
    resolve_timeout_s,
    run_coroutine_sync,
)
from bot.tools.searxng_search import search_internet

logger = logging.getLogger(__name__)

_MAX_RESULTS = 5
_MAX_OUTPUT_CHARS = 1800
_MAX_SNIPPET_CHARS = 320
_DEFAULT_TIMEOUT_S = 20.0


def _timeout_s() -> float:
    return resolve_timeout_s(
        os.getenv("WEB_SEARCH_TIMEOUT_S", str(_DEFAULT_TIMEOUT_S)),
        default=_DEFAULT_TIMEOUT_S,
        minimum=0.05,
        maximum=30.0,
    )


def _bounded(text: str) -> str:
    if len(text) <= _MAX_OUTPUT_CHARS:
        return text
    return text[: _MAX_OUTPUT_CHARS - 1].rstrip() + "…"


async def _search_async(query: str, timeout_s: float):
    import asyncio

    return await asyncio.wait_for(
        search_internet(query, callback=None), timeout=timeout_s
    )


def web_search(query: str, max_results: int = 5) -> str:
    """Search the web for current information and return titles, URLs, and snippets.

    Use this when the user asks for recent facts, news, documentation, or
    anything that needs live web lookup. `max_results` is clamped to 1-5.
    """
    cleaned_query = clean_text(query, 300)
    if not cleaned_query:
        return "Web search needs a non-empty query."
    limit = clamp_int(max_results, default=5, minimum=1, maximum=_MAX_RESULTS)
    timeout_s = _timeout_s()
    try:
        results = run_coroutine_sync(
            _search_async(cleaned_query, timeout_s), timeout_s=timeout_s + 2.0
        )
    except TimeoutError:
        logger.warning("tool.web_search_failed error=TimeoutError")
        return "Web search timed out. Try again in a moment."
    except Exception as exc:
        logger.warning("tool.web_search_failed error=%s", type(exc).__name__)
        return "Web search failed right now."

    if not isinstance(results, list):
        results = []
    lines = [f"Web search results for: {cleaned_query}"]
    count = 0
    for item in results:
        if count >= limit:
            break
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            continue
        title = clean_text(item.get("title") or "Untitled", 120)
        snippet = clean_text(item.get("content") or "", _MAX_SNIPPET_CHARS)
        if len(url) > 1200:
            url = url[:1200]
        record_tool_link(url)
        count += 1
        block = f"{count}. {title}\nURL: {url}"
        if snippet:
            block += f"\n{snippet}"
        lines.append(block)

    if count == 0:
        return "No web search results were found."
    lines.append("Cite the relevant source URLs in the answer.")
    return _bounded("\n".join(lines))
